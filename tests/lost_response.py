"""One-shot loopback fixture for a committed request whose response the caller loses."""

from contextlib import closing
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading

from local_client import local_address


def drop_committed_response(base, token, path, body, key=None, *, method="POST"):
    """Return the upstream JSON after the downstream client observes a disconnect."""
    if method not in ("POST", "PUT"):
        raise ValueError("Expected a POST or PUT fixture request")
    host, port = local_address(base)
    if not path.startswith("/") or path.startswith("//") or not token or key == "":
        raise ValueError("Provide an origin-relative path, scoped token and a nonempty key when supplied")
    payload = json.dumps(body, separators=(",", ":")).encode()
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    if key is not None:
        headers["Idempotency-Key"] = key
    result = []
    failures = []
    interrupted = threading.Event()

    class DropAfterCommit(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args):
            pass

        def forward(self):
            self.close_connection = True
            try:
                if (self.command != method or self.path != path or self.headers.get("Content-Length") != str(len(payload))
                        or any(self.headers.get(k) != v for k, v in headers.items())):
                    raise ValueError("Unexpected fixture request")
                received = self.rfile.read(len(payload))
                if received != payload:
                    raise ValueError("Incomplete fixture request")
                with closing(http.client.HTTPConnection(host, port, timeout=5)) as upstream:
                    upstream.request(method, path, received, headers)
                    response = upstream.getresponse()
                    if not 200 <= response.status < 300:
                        failures.append(f"Upstream {method} returned HTTP {response.status}")
                        return
                    result.append(json.loads(response.read()))
                # Returning without send_response or a body closes the downstream
                # connection after the upstream committed and replied successfully.
            except Exception as error:
                failures.append(f"Forwarding the fixture {method} failed ({type(error).__name__})")

        do_POST = do_PUT = forward

    with HTTPServer(("127.0.0.1", 0), DropAfterCommit) as relay:
        relay.timeout = 5

        def send_fixture():
            try:
                with closing(http.client.HTTPConnection(*relay.server_address, timeout=12)) as client:
                    client.request(method, path, payload, headers)
                    try:
                        client.getresponse()
                    except (http.client.RemoteDisconnected, ConnectionResetError):
                        interrupted.set()
            except Exception as error:
                failures.append(f"Downstream fixture failed ({type(error).__name__})")

        sender = threading.Thread(target=send_fixture, name="lost-response-client")
        sender.start()
        try:
            relay.handle_request()
        finally:
            sender.join(timeout=13)
        if sender.is_alive():
            raise RuntimeError("Downstream fixture client did not terminate")
    if failures:
        raise AssertionError(failures[0])
    if len(result) != 1 or not interrupted.is_set():
        raise AssertionError("Expected one successful upstream request and a lost downstream response")
    return result[0]
