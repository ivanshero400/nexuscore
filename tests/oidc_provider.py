"""Private OIDC protocol fixture with two confidential clients and a real HTTPS callback."""

import base64
from collections import Counter
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import tempfile
import threading
import time
from urllib.parse import parse_qs, unquote_plus, urlencode, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _uint(value):
    return _b64url(value.to_bytes((value.bit_length() + 7) // 8, "big"))


def _fields(query):
    parameters = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=16)
    if any(len(values) != 1 for values in parameters.values()):
        raise ValueError("duplicate parameter")
    return {name: values[0] for name, values in parameters.items()}


def _tls(directory):
    now = datetime.now(timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "NexusCore disposable OIDC test CA")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
          .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, None, None), critical=True)
          .sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(hours=12))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    ca_file = directory / "ca.pem"
    ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    bundle = directory / "listener.pem"
    with os.fdopen(os.open(bundle, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as output:
        output.write(leaf.public_bytes(serialization.Encoding.PEM))
        output.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(bundle)
    bundle.unlink()
    return str(ca_file), context


class _Listener(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, tls_context, handler):
        self.context = tls_context
        super().__init__(("127.0.0.1", 0), handler)

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(5)
        return self.context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), address

    def handle_error(self, request, client_address):
        # Incomplete TLS/HTTP inputs must not log authorization requests.
        pass


@dataclass(frozen=True)
class OIDCClient:
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str


@dataclass(frozen=True)
class _Grant:
    client_id: str
    redirect_uri: str
    challenge: str
    nonce: str
    expires: float


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, status, body, *, headers=None):
        data = json.dumps(body, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)


class _Callback(_Handler):
    def do_GET(self):
        path = urlsplit(self.path)
        if path.path not in self.server.callback_paths or len(path.query) > 4096:
            return self.send_json(404, {"error": "unknown_callback"})
        try:
            args = _fields(path.query)
        except ValueError:
            args = {}
        if not args.get("code") or not args.get("state"):
            return self.send_json(400, {"error": "invalid_callback"})
        self.server.provider._record("callback")
        self.send_json(200, {"received": True})


class _Issuer(_Handler):
    def do_GET(self):
        provider = self.server.provider
        path = urlsplit(self.path)
        if path.path == "/.well-known/openid-configuration":
            provider._record("discovery")
            return self.send_json(200, {
                "issuer": provider.issuer, "authorization_endpoint": provider.issuer + "/authorize",
                "token_endpoint": provider.issuer + "/token", "jwks_uri": provider.issuer + "/jwks",
                "scopes_supported": ["openid"], "response_types_supported": ["code"],
                "subject_types_supported": ["public"], "id_token_signing_alg_values_supported": ["RS256"],
                "token_endpoint_auth_methods_supported": ["client_secret_basic"],
                "code_challenge_methods_supported": ["S256"],
            })
        if path.path == "/jwks":
            return self.send_json(200, {"keys": [provider._jwk()]})
        if path.path != "/authorize":
            return self.send_json(404, {"error": "not_found"})
        try:
            if len(path.query) > 4096:
                raise ValueError("request too large")
            args = _fields(path.query)
            redirect = provider._authorize(args)
        except ValueError:
            return self.send_json(400, {"error": "invalid_request"})
        self.send_json(302, {}, headers={"Location": redirect})

    def do_POST(self):
        if self.path != "/token":
            return self.send_json(404, {"error": "not_found"})
        provider = self.server.provider
        provider._record("token_requests")
        client = provider._authenticated(self.headers.get("Authorization", ""))
        if not client:
            return self.send_json(401, {"error": "invalid_client"}, headers={"WWW-Authenticate": 'Basic realm="oidc"'})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 8192 or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError("invalid token request")
            args = _fields(self.rfile.read(length).decode("ascii"))
        except (UnicodeError, ValueError):
            return self.send_json(400, {"error": "invalid_request"})
        status, payload = provider._exchange(client, args)
        self.send_json(status, payload)


class LocalOIDCProvider:
    def __init__(self, ca_file, issuer, callback):
        self.ca_file = ca_file
        self.issuer = issuer
        self.clients = tuple(OIDCClient(f"fixture-app-{n}", secrets.token_urlsafe(32), f"{callback}/callback/{n}")
                             for n in (1, 2))
        self._lock = threading.Lock()
        self._codes = {}
        self._active = 0
        self._mode = "normal"
        self._keys = [rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2)]
        self._counters = Counter({name: 0 for name in (
            "discovery", "jwks", "authorize", "callback", "token_requests", "token_success", "token_unavailable",
            "token_invalid_grant", "signed_key_1", "signed_key_2", "jwks_key_1", "jwks_key_2")})

    def counts(self):
        with self._lock:
            return dict(self._counters)

    def _record(self, name):
        with self._lock:
            self._counters[name] += 1

    def rotate(self):
        with self._lock:
            if self._active == 1:
                raise RuntimeError("fixture signing key already rotated")
            self._active = 1
            return "key-2"

    def set_token_mode(self, mode):
        if mode not in ("normal", "unavailable", "invalid_grant"):
            raise ValueError("unknown fixture token mode")
        with self._lock:
            self._mode = mode

    def core_env(self, project_a, project_b):
        if project_a == project_b or not all(re.fullmatch(r"[a-f0-9]{24}", p) for p in (project_a, project_b)):
            raise ValueError("two distinct project IDs required")
        env = {"SSL_CERT_FILE": self.ca_file}
        for project, client in zip((project_a, project_b), self.clients, strict=True):
            prefix = "NEXUS_AUTH_" + project.upper() + "_OIDC_"
            env.update({prefix + "ISSUER": self.issuer, prefix + "CLIENT_ID": client.client_id,
                        prefix + "CLIENT_SECRET": client.client_secret, prefix + "REDIRECT_URL": client.redirect_uri})
        return env

    def authorize(self, authorization_url):
        """Visit only this issuer and one of its registered callbacks using verified HTTPS."""
        tls = ssl.create_default_context(cafile=self.ca_file)

        def visit(url, expected):
            parts = urlsplit(url)
            target = urlsplit(expected)
            if (parts.scheme, parts.netloc, parts.path) != (target.scheme, target.netloc, target.path) or parts.fragment:
                raise ValueError("authorization navigation left the registered fixture URL")
            connection = HTTPSConnection("127.0.0.1", target.port, timeout=5, context=tls)
            try:
                connection.request("GET", parts.path + "?" + parts.query)
                response = connection.getresponse()
                response.read(8192)
                return response.status, response.getheader("Location")
            finally:
                connection.close()

        status, location = visit(authorization_url, self.issuer + "/authorize")
        if status != 302 or not location:
            raise RuntimeError(f"issuer rejected authorization request (HTTP {status})")
        parts = urlsplit(location)
        fields = _fields(parts.query)
        client = next((c for c in self.clients if c.redirect_uri == parts._replace(query="").geturl()), None)
        if not client or set(fields) != {"code", "state"}:
            raise RuntimeError("issuer supplied unregistered or incomplete callback")
        status, _ = visit(location, client.redirect_uri)
        if status != 200:
            raise RuntimeError(f"callback rejected authorization (HTTP {status})")
        return fields

    def _authorize(self, args):
        client = next((c for c in self.clients if c.client_id == args.get("client_id")), None)
        if (not client or args.get("redirect_uri") != client.redirect_uri or args.get("response_type") != "code"
                or args.get("scope") != "openid" or args.get("code_challenge_method") != "S256"
                or not re.fullmatch(r"[A-Za-z0-9_-]{43}", args.get("code_challenge", ""))
                or not 1 <= len(args.get("state", "")) <= 256 or not 1 <= len(args.get("nonce", "")) <= 256):
            raise ValueError("invalid authorization request")
        now = time.monotonic()
        code = secrets.token_urlsafe(32)
        with self._lock:
            self._codes = {k: v for k, v in self._codes.items() if v.expires > now}
            if len(self._codes) >= 256:
                raise ValueError("too many pending fixture grants")
            self._codes[code] = _Grant(client.client_id, client.redirect_uri, args["code_challenge"],
                                       args["nonce"], now + 180)
            self._counters["authorize"] += 1
        return client.redirect_uri + "?" + urlencode({"code": code, "state": args["state"]})

    def _authenticated(self, auth):
        scheme, _, encoded = auth.partition(" ")
        if scheme.lower() != "basic" or len(encoded) > 1024:
            return None
        try:
            basic = base64.b64decode(encoded, validate=True).decode("ascii")
            client_id, separator, secret = basic.partition(":")
            if separator:
                client_id, secret = unquote_plus(client_id), unquote_plus(secret).encode()
                return next((c for c in self.clients if c.client_id == client_id
                             and hmac.compare_digest(c.client_secret.encode(), secret)), None)
        except (ValueError, UnicodeError):
            pass
        return None

    def _jwk(self):
        with self._lock:
            version = self._active + 1
            numbers = self._keys[self._active].public_key().public_numbers()
            self._counters["jwks"] += 1
            self._counters[f"jwks_key_{version}"] += 1
        return {"kty": "RSA", "alg": "RS256", "use": "sig", "kid": f"key-{version}",
                "n": _uint(numbers.n), "e": _uint(numbers.e)}

    def _exchange(self, client, args):
        with self._lock:
            if self._mode == "unavailable":
                self._counters["token_unavailable"] += 1
                return 503, {"error": "temporarily_unavailable"}
            code = args.get("code", "")
            grant = self._codes.get(code)
            verifier = args.get("code_verifier", "")
            valid = (grant and args.get("grant_type") == "authorization_code"
                     and grant.client_id == client.client_id and args.get("redirect_uri") == grant.redirect_uri
                     and grant.expires > time.monotonic() and re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)
                     and hmac.compare_digest(_b64url(hashlib.sha256(verifier.encode("ascii")).digest()), grant.challenge))
            if valid:
                del self._codes[code]
            if not valid or self._mode == "invalid_grant":
                self._counters["token_invalid_grant"] += 1
                return 400, {"error": "invalid_grant"}
            version = self._active + 1
            key = self._keys[self._active]
            self._counters["token_success"] += 1
            self._counters[f"signed_key_{version}"] += 1
        now = int(time.time())
        claims = {"iss": self.issuer, "sub": "same-synthetic-subject", "aud": client.client_id,
                  "iat": now, "exp": now + 180, "nonce": grant.nonce}
        header = {"typ": "JWT", "alg": "RS256", "kid": f"key-{version}"}
        signing_input = ".".join(_b64url(json.dumps(part, separators=(",", ":")).encode()) for part in (header, claims))
        signature = key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
        return 200, {"token_type": "Bearer", "access_token": secrets.token_urlsafe(32), "expires_in": 180,
                     "id_token": signing_input + "." + _b64url(signature)}


@contextmanager
def local_oidc_provider():
    with tempfile.TemporaryDirectory(prefix="nexus-oidc-") as directory, ExitStack() as cleanup:
        ca_file, tls = _tls(Path(directory))
        issuer = _Listener(tls, _Issuer)
        cleanup.callback(issuer.server_close)
        callback = _Listener(tls, _Callback)
        cleanup.callback(callback.server_close)
        provider = LocalOIDCProvider(ca_file, f"https://127.0.0.1:{issuer.server_port}",
                                     f"https://127.0.0.1:{callback.server_port}")
        issuer.provider = callback.provider = provider
        callback.callback_paths = {urlsplit(c.redirect_uri).path for c in provider.clients}
        for listener in (issuer, callback):
            thread = threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            cleanup.callback(thread.join)
            cleanup.callback(listener.shutdown)
        yield provider
