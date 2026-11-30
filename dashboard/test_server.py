"""Test the browser-facing operator session independently of the core."""
from contextlib import redirect_stderr
from http.client import HTTPConnection
import io
import json
import threading
import unittest

from server import Console


class Core:
    project = "local-project"

    def schema(self):
        return {"version": 1, "mode": "development", "spec": {"resources": []}}


class ConsoleTest(unittest.TestCase):
    def setUp(self):
        self.logs = redirect_stderr(io.StringIO())
        self.logs.__enter__()
        self.console = Console(("127.0.0.1", 0), Core())
        self.worker = threading.Thread(target=self.console.serve_forever, daemon=True)
        self.worker.start()

    def tearDown(self):
        self.console.shutdown()
        self.worker.join()
        self.console.server_close()
        self.logs.__exit__(None, None, None)

    def hit(self, path, value=None, overrides=None):
        conn = HTTPConnection("127.0.0.1", self.console.server_port, timeout=2)
        headers = {"Host": self.console.host, "Origin": self.console.origin, "X-Nexus-Console": "1", "Content-Type": "application/json"}
        conn.request("GET" if value is None else "POST", path, body=None if value is None else json.dumps(value), headers={**headers, **(overrides or {})})
        r = conn.getresponse()
        body = r.read()
        status, cookie = r.status, r.getheader("Set-Cookie")
        conn.close()
        return status, body, cookie

    def test_operator_session(self):
        self.assertEqual(self.hit("/local/action", {"action": "schema"})[0], 401)
        self.assertEqual(self.hit("/", overrides={"Host": "example.org"})[0], 403)
        secret = self.console.code
        self.assertEqual(self.hit("/local/login", {"code": secret}, {"Origin": "https://example.org"})[0], 403)
        status, _, cookie = self.hit("/local/login", {"code": secret})
        self.assertEqual(status, 200)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        auth = {"Cookie": cookie.split(";")[0]}
        self.assertEqual(self.hit("/local/login", {"code": secret})[0], 403)
        self.assertIn(b'"version": 1', self.hit("/local/action", {"action": "schema"}, auth)[1])
        self.assertEqual(self.hit("/local/action", {"action": "delete_all"}, auth)[0], 400)
        self.assertEqual(self.hit("/local/logout", {}, auth)[0], 200)
        self.assertEqual(self.hit("/local/action", {"action": "schema"}, auth)[0], 401)


if __name__ == "__main__":
    unittest.main()
