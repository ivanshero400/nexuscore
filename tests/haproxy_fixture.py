"""Private HTTPS ingress for testing primary/backup routing against loopback cores."""

from contextlib import contextmanager
import csv
from dataclasses import dataclass, field
from io import StringIO
from ipaddress import ip_address
import os
from pathlib import Path
import re
import socket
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


def _certificate(directory, env):
    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=directory, env=env, check=True,
                       timeout=15, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, umask=0o077)

    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-sha256",
            "-subj", "/CN=NexusCore private ingress test CA", "-keyout", "ca.key", "-out", "ca.pem",
            "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=127.0.0.1",
            "-keyout", "leaf.key", "-out", "leaf.csr")
    (directory / "leaf.ext").write_text(
        "subjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n",
        encoding="ascii",
    )
    openssl("x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
            "-set_serial", "1", "-days", "1", "-sha256", "-extfile", "leaf.ext", "-out", "leaf.pem")
    with open(directory / "ingress.pem", "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as pem:
        pem.write((directory / "leaf.pem").read_bytes())
        pem.write((directory / "leaf.key").read_bytes())


@contextmanager
def tls_ingress(binary, primary_base, backup_base):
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
        _certificate(directory, env)
        ingress = TLSIngress(loopback_port(), directory / "ca.pem", release[1], directory / "stats.sock")
        config = f"""global
    nbthread 1
    stats socket {ingress._stats} mode 600 level user
    stats timeout 2s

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
        process = subprocess.Popen([binary, "-db", "-f", str(config_path)], cwd=directory, env=env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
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
            yield ingress
        finally:
            stop(process)
