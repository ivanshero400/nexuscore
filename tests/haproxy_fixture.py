"""Private HTTPS ingress for testing primary/backup routing against loopback cores."""

from contextlib import contextmanager
import csv
from dataclasses import dataclass, field, replace
from hashlib import sha256
from io import StringIO
from ipaddress import ip_address
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import stat
import subprocess
import tempfile
import time

from local_client import local_address
from restart import stop
from run_database_recovery import loopback_port
from run_queue_recovery import FixtureError, executable


@dataclass(frozen=True)
class TLSIngress:
    port: int
    ca_file: Path
    version: str
    _stats: Path = field(repr=False)
    check_interval_ms: int = 200
    fall: int = 2
    rise: int = 2
    rotation: "CertificateRotation | None" = field(default=None, repr=False, compare=False)

    def _servers(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1)
            client.connect(str(self._stats))
            client.sendall(b"show stat\n")
            client.shutdown(socket.SHUT_WR)
            with client.makefile("r", encoding="utf-8") as stream:
                output = stream.read(1 << 20)
        rows = csv.DictReader(StringIO(output.removeprefix("# ")))
        return {row["svname"]: row for row in rows if row.get("pxname") == "cores"
                and row.get("svname") in ("primary", "backup")}

    def backend_state(self, name):
        """Return HAProxy's current status string for the named server."""
        if name not in ("primary", "backup"):
            raise ValueError("Choose primary or backup")
        servers = self._servers()
        if name not in servers:
            raise FixtureError("HAProxy did not report the requested backend")
        return servers[name]["status"]


def _target(origin):
    host, port = local_address(origin)
    # Pin localhost to a numeric loopback address for the lifetime of the proxy.
    address = ip_address("127.0.0.1" if host == "localhost" else host)
    if not address.is_loopback:
        raise ValueError("HAProxy fixture backends must use loopback")
    return f"[{address}]:{port}" if address.version == 6 else f"{address}:{port}"


def _certificate(directory, env, *, certificate_rotation=False):
    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=directory, env=env, check=True,
                       timeout=15, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, umask=0o077)

    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30" if certificate_rotation else "1", "-sha256",
            "-subj", "/CN=NexusCore private ingress test CA", "-keyout", "ca.key", "-out", "ca.pem",
            "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    (directory / "leaf.ext").write_text(
        "subjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n",
        encoding="ascii",
    )
    def leaf(name, serial, days):
        openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=127.0.0.1",
                "-keyout", name + ".key", "-out", name + ".csr")
        openssl("x509", "-req", "-in", name + ".csr", "-CA", "ca.pem", "-CAkey", "ca.key",
                "-set_serial", str(serial), "-days", str(days), "-sha256", "-extfile", "leaf.ext", "-out", name + ".pem")

    def bundle(destination, cert, key):
        with open(directory / destination, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as pem:
            pem.write((directory / (cert + ".pem")).read_bytes())
            pem.write((directory / (key + ".key")).read_bytes())

    leaf("leaf", 1, 1)
    bundle("ingress.pem", "leaf", "leaf")
    if certificate_rotation:
        leaf("renewed", 2, 14)
        leaf("independent", 3, 14)
        bundle("renewal-bundle.pem", "renewed", "renewed")
        bundle("mismatch-bundle.pem", "renewed", "independent")


class CertificateRotation:
    def __init__(self, directory, port, get_pid, restart):
        self.active_bundle = directory / "ingress.pem"
        self.renewed_bundle = directory / "renewal-bundle.pem"
        self.mismatched_bundle = directory / "mismatch-bundle.pem"
        self._admin = directory / "admin.sock"
        self._get_pid = get_pid
        self._restart = restart
        self._port = port
        self._tls = ssl.create_default_context(cafile=str(directory / "ca.pem"))
        self.initial_sha256 = self._fingerprint(directory / "leaf.pem")
        self.renewed_sha256 = self._fingerprint(directory / "renewed.pem")

    @staticmethod
    def _fingerprint(path):
        return sha256(ssl.PEM_cert_to_DER_cert(path.read_text(encoding="ascii"))).hexdigest()

    @property
    def pid(self):
        return self._get_pid()

    @property
    def pem_mode(self):
        return stat.S_IMODE(self.active_bundle.stat().st_mode)

    def _observed(self):
        with socket.create_connection(("127.0.0.1", self._port), timeout=3) as stream:
            with self._tls.wrap_socket(stream, server_hostname="127.0.0.1") as secure:
                return sha256(secure.getpeercert(binary_form=True)).hexdigest()

    def _command(self, verb, pem=None):
        command = f"{verb} ssl cert {self.active_bundle}".encode("ascii")
        if pem is not None:
            # An empty line terminates HAProxy's multiline command payload.
            command += b" <<\n" + b"\n".join(line for line in pem.splitlines() if line.strip()) + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as control:
            control.settimeout(5)
            control.connect(str(self._admin))
            control.sendall(command + b"\n")
            control.shutdown(socket.SHUT_WR)
            with control.makefile("rb") as stream:
                return stream.read(65536).lower()

    @staticmethod
    def _staged(reply):
        return b"transaction created" in reply or b"transaction updated" in reply

    def _abort(self):
        reply = self._command("abort")
        if b"abort" not in reply and b"no ongoing transaction" not in reply:
            raise FixtureError("HAProxy did not confirm certificate transaction cleanup")

    def _apply(self, pem):
        try:
            if not self._staged(self._command("set", pem)):
                raise FixtureError("HAProxy rejected the valid certificate proposal")
            if b"success!" not in self._command("commit"):
                raise FixtureError("HAProxy could not commit the certificate proposal")
        except BaseException:
            self._abort()
            raise

    def reject_mismatch(self):
        active = self.active_bundle.read_bytes()
        fingerprint = self._observed()
        pid = self.pid
        if not self._staged(self._command("set", self.renewed_bundle.read_bytes())):
            raise FixtureError("HAProxy did not open the mismatch test transaction")
        # First stage a good renewal, then replace that pending proposal with an
        # inconsistent key. Aborting must discard the entire transaction.
        committed = False
        try:
            reply = self._command("set", self.mismatched_bundle.read_bytes())
            if self._staged(reply):
                reply = self._command("commit")
                committed = b"success!" in reply
            mismatch = any(token in reply for token in (b"private key", b"key values mismatch", b"inconsisten", b"key mismatch"))
        finally:
            if committed:
                self._apply(active)
            else:
                self._abort()
        if committed or not mismatch or self.pid != pid or self._observed() != fingerprint or self.active_bundle.read_bytes() != active:
            raise FixtureError("The mismatch trial did not leave the original certificate unchanged")
        return True

    def rotate(self):
        renewal = self.renewed_bundle.read_bytes()
        with tempfile.NamedTemporaryFile(dir=self.active_bundle.parent, delete=False) as pending:
            pending_path = Path(pending.name)
            try:
                os.fchmod(pending.fileno(), 0o600)
                pending.write(renewal)
                pending.flush()
                os.fsync(pending.fileno())
            except BaseException:
                pending_path.unlink(missing_ok=True)
                raise
        try:
            self._apply(renewal)
            if self._observed() != self.renewed_sha256:
                raise FixtureError("The HTTPS listener did not present the committed renewal")
            os.replace(pending_path, self.active_bundle)
            directory_fd = os.open(self.active_bundle.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except BaseException:
            # Reconcile even when a socket or signal interrupted commit or rename.
            # The active file always identifies the last atomic installation.
            self._apply(self.active_bundle.read_bytes())
            raise
        finally:
            pending_path.unlink(missing_ok=True)
        return self.renewed_sha256

    def restart(self):
        return self._restart()


@contextmanager
def tls_ingress(binary, primary_base, backup_base, *, certificate_rotation=False):
    """Start a real HAProxy, wait for both HTTP health checks, then yield TLSIngress."""
    primary, backup = _target(primary_base), _target(backup_base)
    if primary == backup:
        raise ValueError("Use distinct primary and backup endpoints")
    binary = executable(binary)
    env = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH") if k in os.environ}
    env["LC_ALL"] = "C"
    info = subprocess.check_output([binary, "-v"], env=env, text=True, timeout=5,
                                   stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    release = re.search(r"^HAProxy version ((\d+)\.(\d+)[^\s]*)", info, re.MULTILINE)
    if not release or (int(release[2]), int(release[3])) < (2, 6):
        raise FixtureError("The ingress fixture requires HAProxy 2.6 or newer")
    with tempfile.TemporaryDirectory(prefix="nx-ingress-", dir="/tmp") as tmp:
        directory = Path(tmp)
        _certificate(directory, env, certificate_rotation=certificate_rotation)
        ingress = TLSIngress(loopback_port(), directory / "ca.pem", release[1], directory / "stats.sock")
        admin_line = f"    stats socket {directory}/admin.sock mode 600 level admin\n" if certificate_rotation else ""
        config = f"""global
    nbthread 1
    stats socket {ingress._stats} mode 600 level user
{admin_line}    stats timeout 2s

defaults
    mode http
    timeout connect 2s
    timeout client 10s
    timeout server 10s
    timeout check 1s
    retries 0

frontend ingress
    bind 127.0.0.1:{ingress.port} ssl crt {directory}/ingress.pem ssl-min-ver TLSv1.2
    default_backend cores

backend cores
    option httpchk
    http-check send meth GET uri /healthz ver HTTP/1.1 hdr Host localhost
    http-check expect status 200
    no option redispatch
    http-response set-header X-Nexus-Test-Backend %[srv_name]
    default-server inter {ingress.check_interval_ms}ms fall {ingress.fall} rise {ingress.rise}
    server primary {primary} check
    server backup {backup} check backup
"""
        config_path = directory / "haproxy.cfg"
        config_path.write_text(config, encoding="ascii")
        process = None

        def start():
            nonlocal process
            process = subprocess.Popen([binary, "-db", "-f", str(config_path)], cwd=directory, env=env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise FixtureError("HAProxy exited during fixture startup")
                try:
                    rows = ingress._servers()
                except (FileNotFoundError, ConnectionRefusedError, TimeoutError):
                    rows = {}
                if len(rows) == 2 and all(
                    row["status"] == "UP" and row.get("check_status") == "L7OK" and row.get("check_code") == "200"
                    for row in rows.values()
                ):
                    break
                time.sleep(0.05)
            else:
                raise FixtureError("Both loopback backends must pass HAProxy's /healthz check")
        def restart():
            # HAProxy soft-stop drains established sessions and releases listeners.
            process.send_signal(signal.SIGUSR1)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                stop(process)
                raise FixtureError("HAProxy did not complete its graceful shutdown") from None
            start()
            return process.pid

        if certificate_rotation:
            rotation = CertificateRotation(directory, ingress.port, lambda: process.pid, restart)
            ingress = replace(ingress, rotation=rotation)
        try:
            start()
            yield ingress
        finally:
            if process is not None:
                stop(process)
