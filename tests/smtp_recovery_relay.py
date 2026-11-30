"""Disposable authenticated implicit-TLS SMTP receiver for identity recovery tests."""

import base64
from contextlib import contextmanager
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
import hmac
from pathlib import Path
import re
import secrets
import socketserver
import ssl
import subprocess
import tempfile
import threading
from urllib.parse import parse_qs, urlsplit


def _tls(directory):
    ca, ca_key = directory / "ca.pem", directory / "ca.key"
    leaf, key, csr = directory / "listener.pem", directory / "listener.key", directory / "listener.csr"
    extensions = directory / "extensions"
    extensions.write_text("subjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:FALSE\n"
                          "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n")

    def openssl(*args):
        subprocess.run(["openssl", *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=10, check=True)

    generate = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]
    openssl("req", "-x509", *generate, "-days", "1", "-subj", "/CN=NexusCore disposable SMTP CA",
            "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0", "-addext", "keyUsage=critical,keyCertSign",
            "-keyout", ca_key, "-out", ca)
    openssl("req", "-new", *generate, "-subj", "/CN=127.0.0.1", "-keyout", key, "-out", csr)
    openssl("x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key, "-set_serial", "2", "-days", "1",
            "-extfile", extensions, "-out", leaf)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(leaf, key)
    for path in (ca_key, key, csr, extensions, leaf):
        path.unlink()
    return tls, str(ca)


@dataclass(frozen=True, repr=False)
class CapturedMail:
    recipient: str
    link: str
    project: str
    purpose: str
    token: str


def _parse_mail(recipient, raw):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    if message.get_content_type() != "text/plain" or str(message.get("To", "")).strip() != recipient:
        raise ValueError("unexpected fixture mail headers")
    links = [line.strip() for line in message.get_content().splitlines() if line.strip().startswith("https://")]
    if len(links) != 1:
        raise ValueError("expected exactly one confirmation link")
    url = urlsplit(links[0])
    fields = parse_qs(url.fragment, strict_parsing=True, keep_blank_values=True, max_num_fields=3)
    if (not url.hostname or url.username is not None or url.password is not None
            or set(fields) != {"project", "purpose", "token"} or any(len(v) != 1 or not v[0] for v in fields.values())):
        raise ValueError("invalid confirmation link")
    return CapturedMail(recipient, links[0], fields["project"][0], fields["purpose"][0], fields["token"][0])


class _Relay:
    def __init__(self, ca_file, address):
        self.ca_file = ca_file
        self.address = address
        self._user = "fixture-" + secrets.token_hex(8)
        self._password = secrets.token_urlsafe(32)
        self._sender = "identity@example.test"
        self._condition = threading.Condition()
        self._armed = None
        self._held = None
        self._decision = None
        self._stopped = False
        self._mail = []
        self._counts = dict.fromkeys(("authenticated", "data_received", "accepted", "rejected", "held", "released"), 0)

    @property
    def core_env(self):
        return {"NEXUS_SMTP_ADDR": self.address, "NEXUS_SMTP_FROM": self._sender,
                "NEXUS_SMTP_USER": self._user, "NEXUS_SMTP_PASSWORD": self._password,
                "NEXUS_AUTH_LINK_URL": "https://127.0.0.1/auth/complete", "SSL_CERT_FILE": self.ca_file}

    def counts(self):
        with self._condition:
            return dict(self._counts)

    def _arm(self, mode):
        with self._condition:
            if self._stopped or self._held is not None or self._armed is not None:
                raise RuntimeError("SMTP fixture already holds or awaits a delivery")
            self._armed = mode

    def hold_next(self):
        self._arm("hold")

    def reject_next(self):
        self._arm("reject")

    def wait_held(self, timeout=5):
        with self._condition:
            if not self._condition.wait_for(lambda: self._held is not None or self._stopped, timeout):
                raise TimeoutError("no SMTP DATA received before the fixture deadline")
            if self._held is None:
                raise RuntimeError("SMTP fixture closed")
            return self._held

    def release_held(self, accept=True):
        with self._condition:
            if self._held is None or self._decision is not None:
                raise RuntimeError("no pending SMTP reply")
            previous = self._counts["released"]
            self._decision = bool(accept)
            self._condition.notify_all()
            if not self._condition.wait_for(lambda: self._counts["released"] > previous, 5):
                raise TimeoutError("SMTP relay failed to finish held delivery")

    def latest(self, recipient, purpose=None):
        with self._condition:
            for mail in reversed(self._mail):
                if mail.recipient == recipient and (purpose is None or mail.purpose == purpose):
                    return mail
        raise LookupError("no matching captured fixture message")

    def _authenticate(self, encoded):
        try:
            plain = base64.b64decode(encoded, validate=True)
        except ValueError:
            return False
        expected = b"\0" + self._user.encode() + b"\0" + self._password.encode()
        accepted = hmac.compare_digest(plain, expected)
        if accepted:
            with self._condition:
                self._counts["authenticated"] += 1
        return accepted

    def _receive(self, mail):
        with self._condition:
            if self._stopped or len(self._mail) >= 128:
                return False
            self._mail.append(mail)
            mode, self._armed = self._armed, None
            self._counts["data_received"] += 1
            accept = mode != "reject"
            if mode == "hold":
                self._held, self._decision = mail, None
                self._counts["held"] += 1
                self._condition.notify_all()
                self._condition.wait_for(lambda: self._decision is not None or self._stopped, 15)
                accept = self._decision is True and not self._stopped
                self._held, self._decision = None, None
                self._counts["released"] += 1
                self._condition.notify_all()
            self._counts["accepted" if accept else "rejected"] += 1
            return accept

    def _close(self):
        with self._condition:
            self._stopped = True
            self._condition.notify_all()


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = False

    def __init__(self, tls):
        self.tls = tls
        super().__init__(("127.0.0.1", 0), _SMTP)

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(5)
        return self.tls.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), address

    def handle_error(self, request, client_address):
        # A killed test core can disconnect before the SMTP acknowledgement.
        pass


class _SMTP(socketserver.StreamRequestHandler):
    def handle(self):
        relay = self.server.relay
        self.wfile.write(b"220 localhost ESMTP\r\n")
        authenticated = sender = False
        recipient = None
        for _ in range(32):
            line = self.rfile.readline(2049)
            if not line or len(line) > 2048 or not line.endswith(b"\r\n"):
                return
            command, _, argument = line[:-2].partition(b" ")
            command = command.upper()
            if command in (b"EHLO", b"HELO"):
                reply = b"250-localhost\r\n250 AUTH PLAIN\r\n"
            elif command == b"AUTH":
                mechanism, _, encoded = argument.partition(b" ")
                if mechanism.upper() != b"PLAIN" or authenticated:
                    reply = b"504 unsupported authentication\r\n"
                else:
                    if not encoded:
                        self.wfile.write(b"334 \r\n")
                        encoded = self.rfile.readline(2049).strip()
                    authenticated = relay._authenticate(encoded)
                    reply = b"235 authenticated\r\n" if authenticated else b"535 authentication rejected\r\n"
            elif command == b"QUIT":
                self.wfile.write(b"221 bye\r\n")
                return
            elif not authenticated:
                reply = b"530 authentication required\r\n"
            elif command == b"MAIL":
                sender = argument.upper() == ("FROM:<" + relay._sender + ">").upper().encode()
                recipient = None
                reply = b"250 sender ok\r\n" if sender else b"550 sender refused\r\n"
            elif command == b"RCPT" and sender:
                address = re.fullmatch(rb"TO:<([^\s<>@]+@[^\s<>@]+)>", argument, re.IGNORECASE)
                if address is None or recipient is not None:
                    reply = b"550 recipient refused\r\n"
                else:
                    recipient = address[1].decode("ascii")
                    reply = b"250 recipient ok\r\n"
            elif command == b"DATA" and sender and recipient:
                self.wfile.write(b"354 end with dot\r\n")
                data = bytearray()
                while len(data) < 65536:
                    line = self.rfile.readline(8193)
                    if not line or len(line) > 8192:
                        return
                    if line == b".\r\n":
                        break
                    data.extend(line[1:] if line.startswith(b"..") else line)
                else:
                    return
                try:
                    mail = _parse_mail(recipient, bytes(data))
                except (UnicodeError, ValueError):
                    self.wfile.write(b"554 unrecognized fixture message\r\n")
                    return
                accepted = relay._receive(mail)
                reply = b"250 accepted\r\n" if accepted else b"451 try later\r\n"
                sender, recipient = False, None
            elif command == b"RSET":
                sender, recipient = False, None
                reply = b"250 reset\r\n"
            else:
                reply = b"503 unexpected command\r\n"
            self.wfile.write(reply)


@contextmanager
def local_smtp_relay():
    with tempfile.TemporaryDirectory(prefix="nexus-smtp-") as directory:
        tls, ca_file = _tls(Path(directory))
        with _Server(tls) as server:
            relay = _Relay(ca_file, f"127.0.0.1:{server.server_address[1]}")
            server.relay = relay
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            try:
                yield relay
            finally:
                relay._close()
                server.shutdown()
                thread.join()
