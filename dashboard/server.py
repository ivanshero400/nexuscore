#!/usr/bin/env python3
"""Local single-operator NexusCore console. Credentials are retained on the server."""
from __future__ import annotations

import argparse
from collections import deque
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
from contextlib import closing
from urllib.parse import parse_qs, urlsplit
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk" / "python"))
from nexuscore import NexusClient, NexusError
import nexus_archives

STATIC = Path(__file__).resolve().parent / "static"
ASSETS = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"), "/style.css": ("style.css", "text/css; charset=utf-8")}


class Console(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, client):
        self.client = client
        self.state_lock = threading.Lock()
        self.session = None
        self.expires = 0
        self.failures = deque()
        self.export_dir = None
        super().__init__(address, Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = "http://" + self.host
        self.new_login()

    def new_login(self):
        self.session = None
        self.code = secrets.token_urlsafe(24)
        print(f"Open {self.origin} and enter the single-use console code:\n{self.code}", file=sys.stderr, flush=True)

    def valid_session(self, value):
        with self.state_lock:
            if self.session and time.monotonic() >= self.expires:
                self.new_login()
            return bool(self.session and secrets.compare_digest(self.session, value))

    def login(self, code):
        with self.state_lock:
            now = time.monotonic()
            while self.failures and self.failures[0] < now - 60:
                self.failures.popleft()
            if len(self.failures) >= 8:
                raise NexusError(429, {"code": "login_rate_limited"})
            if not isinstance(code, str) or not code.isascii() or not self.code or not secrets.compare_digest(self.code, code):
                self.failures.append(now)
                raise NexusError(403, {"code": "invalid_console_code"})
            self.code = None
            self.session = secrets.token_urlsafe(32)
            self.expires = now + 8 * 3600
            self.failures.clear()
            return self.session

    def issue(self, role):
        if not isinstance(role,str) or (role not in ("reader", "writer") and not re.fullmatch(r"(?:function|operation|queue|role):[a-z][a-z0-9_]{0,47}",role)):
            raise ValueError("Choose a project application role")
        with self.state_lock:
            if self.export_dir is None:
                self.export_dir = Path(tempfile.mkdtemp(prefix="nexus-issued-"))
            fd, name = tempfile.mkstemp(dir=self.export_dir, suffix=".json")
            try:
                with os.fdopen(fd, "w") as f:
                    value = self.client.issue_key(role)
                    json.dump(value, f)
                return {"credential_file": name}
            except BaseException:
                Path(name).unlink(missing_ok=True)
                raise


class Handler(BaseHTTPRequestHandler):
    server: Console
    server_version = "NexusConsole"

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *_):
        pass

    def reply(self, status, value, *, content_type="application/json", cookie=None):
        raw = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'; img-src 'self'")
        if content_type == "application/octet-stream":
            self.send_header("Content-Disposition", 'attachment; filename="attachment.bin"')
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(raw)

    def allowed_host(self):
        return self.headers.get_all("Host") == [self.server.host]

    def signed_in(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            value = cookie["nexus_session"].value if "nexus_session" in cookie else ""
            return value.isascii() and self.server.valid_session(value)
        except CookieError:
            return False

    def do_GET(self):
        if not self.allowed_host():
            return self.reply(403, {"code": "host_denied"})
        if match := re.fullmatch(r"/local/files/([0-9a-f]{64})",self.path):
            if not self.signed_in():
                return self.reply(401, {"code":"console_login_required"})
            try:
                return self.reply(200,self.server.client.download(match[1]),content_type="application/octet-stream")
            except NexusError as exc:
                return self.reply(exc.status,exc.details)
        if self.path == "/local/session":
            active = self.signed_in()
            return self.reply(200, {"signed_in": active, **({"project": self.server.client.project} if active else {})})
        asset = ASSETS.get(self.path)
        if not asset:
            return self.reply(404, {"code": "not_found"})
        self.reply(200, (STATIC / asset[0]).read_bytes(), content_type=asset[1])

    def do_POST(self):
        if not self.allowed_host() or self.headers.get_all("Origin") != [self.server.origin] or self.headers.get("X-Nexus-Console") != "1":
            return self.reply(403, {"code": "origin_denied"})
        if urlsplit(self.path).path == "/local/upload":
            if not self.signed_in():
                return self.reply(401, {"code":"console_login_required"})
            if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Type") != "application/octet-stream":
                return self.reply(415, {"code":"expected_octets"})
            try:
                size = int(self.headers.get("Content-Length","0"))
                if not 0 < size <= 1 << 20:
                    return self.reply(413,{"code":"file_size"})
                name, = parse_qs(urlsplit(self.path).query).get("name",[])
                return self.reply(200,self.server.client.upload(name,self.rfile.read(size)))
            except ValueError:
                return self.reply(400,{"code":"invalid_request"})
            except NexusError as exc:
                return self.reply(exc.status,exc.details)
        if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self.reply(415, {"code": "expected_json"})
        try:
            length = int(self.headers.get("Content-Length", "-1"))
            if not 0 <= length <= 1024 * 1024:
                return self.reply(413, {"code": "invalid_length"})
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")
            if self.path == "/local/login":
                token = self.server.login(data.get("code"))
                return self.reply(200, {}, cookie=f"nexus_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=28800")
            if not self.signed_in():
                return self.reply(401, {"code": "console_login_required"})
            if self.path == "/local/logout":
                with self.server.state_lock:
                    self.server.new_login()
                return self.reply(200, {}, cookie="nexus_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
            if self.path != "/local/action":
                return self.reply(404, {"code": "not_found"})
            value = self.action(data.get("action"), data.get("args", {}))
            self.reply(200, value)
        except NexusError as exc:
            self.reply(exc.status, exc.details)
        except (ValueError, KeyError, TypeError, RecursionError):
            self.reply(400, {"code": "invalid_request"})
        except OSError:
            self.reply(500, {"code": "local_io_failure"})

    def action(self, name, a):
        if not isinstance(name, str) or not isinstance(a, dict):
            raise ValueError()
        core = self.server.client
        if name in ("schema", "openapi", "audit", "capabilities", "keys", "freeze", "versions", "providers", "files", "metrics"):
            return getattr(core, name)()
        if name == "issue":
            return self.server.issue(a["role"])
        if name == "revoke":
            return core.revoke_key(a["id"])
        if name in ("plan", "apply"):
            return core.change_schema(a["base_version"], a["spec"], plan=name == "plan")
        if name == "identity_instructions":
            return core.identity_instructions(a["method"])
        if name == "function":
            return core.function(a["name"],a["args"])
        if name == "guide":
            return core.guide(a["topic"])
        if name == "delete_file":
            return core.delete_file(a["id"])
        if name == "enqueue":
            return core.enqueue(a["channel"],a["payload"],a["idempotency_key"],delay_seconds=a["delay_seconds"])
        if name == "job":
            return core.job(a["id"])
        if name == "watch":
            with closing(core.events(a["resource"],a.get("after"))) as stream:
                return {"event_id":next(stream,None)}
        if name == "export_archive":
            return nexus_archives.save(core)
        if name == "import_archive":
            return nexus_archives.restore(core,a["archive_id"])
        if name == "operation":
            return core.operation(a["name"], a["data"], a["idempotency_key"])
        if name == "instructions":
            return core.instructions(a["provider"])
        if name == "records":
            return core.records(a["resource"], record_id=a.get("id"), method=a.get("method", "GET"), data=a.get("data"), query=a.get("query"))
        raise ValueError()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=7878)
    args = parser.parse_args()
    try:
        client = NexusClient.from_env()
    except (ValueError, KeyError):
        sys.exit("Set NEXUS_URL, NEXUS_PROJECT_ID and NEXUS_PROJECT_KEY for the console process.")
    with Console(("127.0.0.1", args.port), client) as console:
        try:
            console.serve_forever()
        except KeyboardInterrupt:
            pass
