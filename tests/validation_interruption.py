"""Hold an actual validation worker at input EOF, then interrupt its private issuing API."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack, suppress
import base64
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import socket
import struct
import sys
from tempfile import mkdtemp
import termios
import time

from releases import verify
from run_function_parent_loss import milliseconds, subreaper, verified_issuer
from run_worker_recovery import exited


SELECTOR = "--validate-module-v1"
WIRE_LIMIT = 1 << 20
# This branch only runs for the armed issuer. Preserve stdout/stderr, the original wire bytes
# and the direct-child PID through exec. In particular, restore blocking mode for Go's stdin.
BRIDGE = """import os, socket, struct, sys
gate, worker = sys.argv[1:3]
job = sys.stdin.buffer.read(1048577)
if not 0 < len(job) <= 1048576:
    sys.exit(1)
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
    s.settimeout(0.8)
    s.connect(gate)
    s.sendall(struct.pack('!IQ', len(job), os.fstat(s.fileno()).st_ino) + job)
    s.setblocking(True)
    os.dup2(s.fileno(), 0)
os.execv(worker, [worker, *sys.argv[3:]])
"""


def validation_launcher(directory, worker):
    """Return a private executable path to pass as private_database_core(..., worker_binary=...)."""
    private = Path(mkdtemp(prefix="validator-", dir=directory)).resolve()
    real = private / "shipped-worker"
    shutil.copyfile(worker, real)
    real.chmod(0o700)
    launcher = private / "launcher"
    prefix, binary, python = (shlex.quote(str(x)) for x in (private / "arm-", real, sys.executable))
    launcher.write_text(f"""#!/bin/sh
gate={prefix}$PPID
if [ "$1" = "{SELECTOR}" ] && [ -S "$gate" ]; then
    exec {python} -I -c {shlex.quote(BRIDGE)} "$gate" {binary} "$@"
fi
exec {binary} "$@"
""", encoding="utf-8")
    launcher.chmod(0o700)
    return launcher


def read_exact(conn, size):
    data = bytearray()
    while len(data) < size:
        part = conn.recv(size - len(data))
        if not part:
            raise AssertionError("Validation bridge closed before sending its complete request")
        data.extend(part)
    return bytes(data)


def worker_ready(pid, child_fd, issuer, real, inode, deadline):
    proc = Path(f"/proc/{pid}")
    expected = [os.fsencode(real), SELECTOR.encode(), b""]
    while time.monotonic() < deadline and not exited(child_fd):
        try:
            if ((proc / "exe").samefile(real) and (proc / "cmdline").read_bytes().split(b"\0") == expected and
                    os.readlink(proc / "fd/0") == f"socket:[{inode}]" and
                    int((proc / "stat").read_text().rsplit(")", 1)[1].split()[1]) == issuer.pid):
                return
        except (ProcessLookupError, FileNotFoundError):
            pass
        time.sleep(0.001)
    raise AssertionError("Did not observe the direct shipped validator reading the instrumented socket")


def interrupt_validation(launcher, core, issuer, submit, expected_module):
    """Submit one real request and return nonsecret observations. submit() returns (status, body)."""
    real = Path(launcher).parent / "shipped-worker"
    arm = real.parent / f"arm-{issuer.pid}"
    with subreaper(), verified_issuer(issuer, core) as core_fd, ThreadPoolExecutor(max_workers=1) as requests, ExitStack() as stack:
        listener = stack.enter_context(closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)))
        listener.bind(str(arm))
        stack.callback(arm.unlink, missing_ok=True)
        listener.listen(1)
        listener.settimeout(3)
        request = requests.submit(submit)
        conn, _ = listener.accept()
        stack.enter_context(closing(conn))
        arm.unlink()
        conn.settimeout(0.75)
        admitted = time.monotonic()
        cutoff = admitted + 0.60
        pid, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        verify(uid == os.getuid() and pid > 0, "Unexpected validation bridge peer")
        child_fd = os.pidfd_open(pid)
        stack.callback(os.close, child_fd)
        length, inode = struct.unpack("!IQ", read_exact(conn, 12))
        verify(0 < length <= WIRE_LIMIT, "Unexpected validation request size")
        payload = read_exact(conn, length)
        job = json.loads(payload)
        module_hash = hashlib.sha256(base64.b64decode(job["bytecode"], validate=True)).hexdigest()
        verify(job == {"bytecode": expected_module["module"], "arity": expected_module["arity"], "deadline": 10**9}
               and module_hash == expected_module["sha256"], "The admitted validation job differs from the signed module")
        worker_ready(pid, child_fd, issuer, real, inode, cutoff)
        conn.sendall(payload)
        # Linux's Unix-stream send queue retains the data until the peer consumes it. We are
        # still the sole writer. io.ReadAll in the shipped worker cannot complete without EOF.
        def queued():
            return struct.unpack("i", fcntl.ioctl(conn.fileno(), termios.TIOCOUTQ, bytes(4)))[0]
        while queued() and time.monotonic() < cutoff:
            time.sleep(0.001)
        verify(time.monotonic() < cutoff and queued() == 0 and not exited(child_fd) and not request.done(),
               "Could not confirm the live validator consumed the full request before its deadline")

        reaped = False
        forced = False
        sent = time.monotonic()
        try:
            signal.pidfd_send_signal(core_fd, signal.SIGKILL)
            verify(exited(core_fd, 2000) and issuer.wait(timeout=1) == -signal.SIGKILL,
                   "Private API did not exit on SIGKILL")
            before_eof = exited(child_fd, 350)
            if not before_eof:
                # A legacy orphan has no HTTP supervisor deadline while blocked on input.
                # End its genuine frame and give it a bounded chance to finish before cleanup.
                conn.shutdown(socket.SHUT_WR)
            if not exited(child_fd, 2000):
                forced = True
                signal.pidfd_send_signal(child_fd, signal.SIGKILL)
            verify(exited(child_fd, 1500), "Exact validation worker did not exit")
            observed = time.monotonic()
            event = os.waitid(os.P_PIDFD, child_fd, os.WEXITED)
            reaped = True
            verify(event.si_pid == pid, "Subreaper observed a different worker")
        finally:
            if not reaped and exited(core_fd, 1000):
                with suppress(OSError):
                    conn.shutdown(socket.SHUT_WR)
                if not exited(child_fd, 2000):
                    signal.pidfd_send_signal(child_fd, signal.SIGKILL)
                if exited(child_fd, 1500):
                    os.waitid(os.P_PIDFD, child_fd, os.WEXITED)

        transport, http_status = None, None
        try:
            http_status, _ = request.result(timeout=3)
        except (http.client.RemoteDisconnected, ConnectionResetError, ConnectionAbortedError, BrokenPipeError) as exc:
            transport = type(exc).__name__
        worker_signal = signal.Signals(event.si_status).name if event.si_code in (os.CLD_KILLED, os.CLD_DUMPED) else None
        return {"boundary": "Complete original validation request consumed by real worker; EOF withheld before compilation",
                "selector": SELECTOR, "validation_payload_bytes": length, "module_sha256": module_hash,
                "arity": job["arity"], "worker_deadline_ns": job["deadline"],
                "issuer_signal": "SIGKILL", "worker_signal": worker_signal, "worker_waitid_code": event.si_code,
                "worker_waitid_status": event.si_status, "worker_exited_before_eof": before_eof,
                "worker_cleanup_sigkill": forced, "worker_reaped": reaped, "client_http_status": http_status,
                "client_transport_exception": transport, "gate_to_signal_ms": milliseconds(sent, admitted),
                "signal_to_observed_worker_exit_ms": milliseconds(observed, sent)}
