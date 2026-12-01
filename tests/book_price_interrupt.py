"""Interrupt one native quote worker after a signed bookstore update commits."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import shlex
import signal
import socket
import struct
import sys
import termios
import time

from book_price_traffic import PRIMARY_AFTER, expected_price
from local_client import Api
from releases import verify
from run_worker_recovery import exited


# Relay the core's complete job to a fixture socket and exec the same worker.
# The peer returns those exact bytes and holds EOF, so the native worker waits
# on its usual bounded stdin read while the one-second core deadline runs.
GATE_CLIENT = """import os, socket, sys
path, worker, *args = sys.argv[1:]
payload = sys.stdin.buffer.read(4097)
if not 0 < len(payload) <= 4096:
    sys.exit(1)
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as gate:
    gate.connect(path)
    gate.sendall(payload)
    gate.shutdown(socket.SHUT_WR)
    os.dup2(gate.fileno(), 0)
    os.execv(worker, [worker, *args])
"""


def price_worker_shim(directory, worker):
    """Gate only the requested fixture issuer; ordinary requests exec the shipped binary directly."""
    shim = directory / "price-worker"
    prefix = shlex.quote(str(directory / "price-gate"))
    python = shlex.quote(sys.executable)
    native = shlex.quote(str(Path(worker).resolve()))
    shim.write_text(f"""#!/bin/sh
gate={prefix}-$PPID
if [ "$1" = "__isolated_worker" ] && [ -S "$gate" ]; then
    exec {python} -I -c {shlex.quote(GATE_CLIENT)} "$gate" {native} "$@"
fi
exec {native} "$@"
""", encoding="utf-8")
    shim.chmod(0o700)
    return shim


@contextmanager
def held_worker(listener, path, issuer, native, request, args):
    connection, _ = listener.accept()
    with closing(connection):
        path.unlink()  # Future invocations use the native worker normally.
        connection.settimeout(0.75)
        pid, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                                struct.calcsize("3i")))
        verify(uid == os.geteuid(), "Unexpected fixture worker UID")
        fd = os.pidfd_open(pid)
        try:
            with connection.makefile("rb") as stream:
                payload = stream.read(4097)
            verify(0 < len(payload) <= 4096, "Expected a bounded two-argument pricing job")
            job = json.loads(payload)
            verify(job["expression"] == PRIMARY_AFTER and job["args"] == list(args) and "module" not in job,
                   "The admitted job did not contain the expected pre-update formula and arguments")
            connection.sendall(payload)
            proc = Path(f"/proc/{pid}")
            # The launcher execs in place. Wait for both the actual executable
            # and an empty kernel send queue (the worker has read the job bytes).
            limit = time.monotonic() + 0.5
            while time.monotonic() < limit and not request.done() and not exited(fd):
                queued, = struct.unpack("i", fcntl.ioctl(connection, termios.TIOCOUTQ, struct.pack("i", 0)))
                if not queued and (proc / "exe").samefile(native):
                    break
                time.sleep(0.001)
            else:
                raise AssertionError("Native quote worker did not read the held job before its deadline")
            fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
            argv = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
            verify(issuer.poll() is None and int(fields[1]) == issuer.pid and
                   (proc / "exe").samefile(native) and argv == [os.fsencode(native), b"__isolated_worker"] and
                   not exited(fd), "Socket peer did not match this fixture's direct native worker")
            yield fd
        finally:
            os.close(fd)


def quote(base, store, args):
    route, key, _ = store
    with closing(Api(base, key)) as client:
        status, raw, headers = client.raw_with_headers("POST", route, {"args": list(map(str, args))})
    return status, headers.get("Nexus-Definition-Version"), json.loads(raw)


def interrupt_quote(fixture, peer, directory, worker, stores, apply_release):
    """Run between signed revisions; apply_release must acknowledge v3 restoring the initial formula."""
    primary, neighbor = stores["primary"], stores["neighbor"]
    old_version = primary[2]
    args = (299, 3)
    observations = {}

    def success(phase, base, name, formula_phase, revision):
        status, header, body = quote(base, stores[name], args)
        expected = expected_price(name, formula_phase, *args)
        verify(status == 200 and header == str(revision) and body == {"result": str(expected)},
               f"{phase}: wrong {name} quote or version (HTTP {status})")
        observations[phase] = {"http": status, "result_minor": expected, "version": revision}

    def error(reply, status, code):
        actual, header, body = reply
        verify(actual == status and header is None and "result" not in body and
               body.get("error", {}).get("code") == code,
               f"Expected {code} without a quote or version header (HTTP {actual})")
        return {"http": actual, "code": code, "definition_version_header": header}

    success("primary_before_fault", fixture.base, "primary", "after", old_version)
    issuer = fixture.process
    path = directory / f"price-gate-{issuer.pid}"
    with ThreadPoolExecutor(max_workers=1) as pool, closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)) as listener:
        listener.bind(str(path))
        try:
            listener.listen(1)
            listener.settimeout(2)
            started = time.monotonic()
            pending = pool.submit(quote, fixture.base, primary, args)
            with held_worker(listener, path, issuer, Path(worker).resolve(), pending, args) as fd:
                busy = error(quote(fixture.base, primary, args), 429, "worker_busy")
                new_version = apply_release()
                verify(new_version == old_version + 1, "Unexpected acknowledged pricing revision")
                success("same_issuer_neighbor_while_held", fixture.base, "neighbor", "after", neighbor[2])
                success("second_replica_primary_after_ack_while_held", peer, "primary", "before", new_version)
                sent = time.monotonic()
                verify(sent - started < 0.85 and not pending.done() and not exited(fd),
                       "Old invocation did not survive the release with time left before its deadline")
                signal.pidfd_send_signal(fd, signal.SIGKILL)
                failure = error(pending.result(timeout=3), 503, "worker_unavailable")
                observed = time.monotonic()
                verify(exited(fd, 1000) and issuer.poll() is None, "Fixture worker or issuing core had unexpected liveness")
        finally:
            path.unlink(missing_ok=True)
    success("same_issuer_primary_retry", fixture.base, "primary", "before", new_version)
    success("second_replica_neighbor_after_fault", peer, "neighbor", "after", neighbor[2])
    return {"unit_price_minor": args[0], "quantity": args[1], "admitted_formula_version": old_version,
            "acknowledged_version_before_signal": new_version, "native_worker_read_job_before_eof": True,
            "direct_child_and_executable_verified": True, "signal_via": "pidfd", "signal": "SIGKILL",
            "pidfd_exited": True, "busy": busy, "interrupted": failure, "quotes": observations,
            "dispatch_to_signal_ms": round(1000 * (sent - started), 3),
            "signal_to_http_ms": round(1000 * (observed - sent), 3)}
