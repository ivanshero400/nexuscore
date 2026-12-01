"""Exercise the generated Flask app with temporary manifests and fresh credentials."""

import io
import json
import os
from pathlib import Path
import runpy
import secrets
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from werkzeug.test import EnvironBuilder


TEMPLATES = Path(__file__).resolve().parents[1] / "flask"


class ExportedAppTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ("app.py", "formula.py"):
            shutil.copy(TEMPLATES / name, self.root / name)
        self.project = "7a" * 12
        manifest = {"format": "nexuscore.flask-functions.v1", "project_id": self.project,
                    "definition_version": 7, "definition_digest": "aa" * 32,
                    "functions": {"echo": {"arity": 1, "expression": "arg0"},
                                  "total": {"arity": 2, "expression": "require(arg0 > 0, arg0 * arg1)"}}}
        (self.root / "manifest.json").write_text(json.dumps(manifest))
        self.keys = {f: secrets.token_urlsafe(32) for f in manifest["functions"]}
        self.keys_file = self.root / "keys.json"
        self.keys_file.write_text(json.dumps(self.keys))
        self.keys_file.chmod(0o600)
        self.auth = {"Authorization": "Bearer " + self.keys["echo"]}
        self.url = "/v1/projects/" + self.project + "/functions/echo"

    def client(self, configured=True):
        with patch.object(sys, "path", [str(self.root), *sys.path]), patch.dict(
            os.environ, {"NEXUS_EXPORT_KEYS_FILE": str(self.keys_file) if configured else ""}
        ):
            return runpy.run_path(str(self.root / "app.py"))["app"].test_client()

    def test_i64_and_wire_contract(self):
        client = self.client()
        for arg, expected in [("+00012", "12"), ("-0", "0"), (str(2**63 - 1), str(2**63 - 1)),
                              (str(-(2**63)), str(-(2**63)))]:
            reply = client.post(self.url, json={"args": [arg]}, headers=self.auth)
            self.assertEqual((reply.status_code, reply.json, reply.headers.get("Nexus-Definition-Version")),
                             (200, {"result": expected}, "7"))
            self.assertEqual(reply.headers.get("Cache-Control"), "no-store")
        for raw in (b'{"args":["3"],"args":["2"]}', b'{"ARGS":["3"]}', b'{"args":["2"]}{}',
                    b'{"args":null}', b'{"args":[3]}', b'{"args":["9223372036854775808"]}',
                    b'{"args":["-9223372036854775809"]}', b'{"args":["1","2"]}', b'{"args":["\xff"]}'):
            reply = client.post(self.url, data=raw, headers=self.auth)
            self.assertEqual((reply.status_code, reply.json["error"]["code"]), (400, "invalid_arguments"))
            self.assertNotIn("Nexus-Definition-Version", reply.headers)

    def test_bounded_fixed_and_streamed_body(self):
        client = self.client()
        maximum = b'{"args":["1"]}'.ljust(4096, b" ")
        for raw, status in ((maximum, 200), (maximum + b" ", 400), (maximum + b"x" * 4096, 400)):
            expected_code = "invalid_request" if status == 400 else None
            fixed = client.post(self.url, data=raw, headers=self.auth)
            self.assertEqual((fixed.status_code, fixed.json.get("error", {}).get("code")), (status, expected_code))
            builder = EnvironBuilder(path=self.url, method="POST", headers=self.auth)
            self.addCleanup(builder.close)
            environ = builder.get_environ()
            environ.pop("CONTENT_LENGTH", None)
            stream = io.BytesIO(raw)
            environ.update({"wsgi.input": stream, "wsgi.input_terminated": True})
            statuses = []
            reply = client.application(environ, lambda status_line, _: statuses.append(status_line))
            try:
                body = json.loads(b"".join(reply))
                self.assertEqual((int(statuses[0].split()[0]), body.get("error", {}).get("code")), (status, expected_code))
                self.assertLessEqual(stream.tell(), 4097)
            finally:
                reply.close()

    def test_access_and_domain_errors(self):
        client = self.client()
        for path, headers, status in ((self.url, {}, 401), (self.url, {"Authorization": "Bearer " + self.keys["total"]}, 403),
                                      (self.url + "_unknown", self.auth, 403),
                                      (self.url.replace(self.project, "fb" * 12), self.auth, 403)):
            reply = client.post(path, data=b"{}", headers=headers)
            self.assertEqual(reply.status_code, status)
            self.assertNotIn("Nexus-Definition-Version", reply.headers)
        self.assertEqual(client.get("/healthz").json, {"status": "ok"})
        self.assertEqual(client.get(self.url).json["error"]["code"], "method_not_allowed")
        self.assertEqual(client.get("/manifest.json").status_code, 404)
        for args, code in ((["0", "5"], "function_precondition"),
                           ([str(2**63 - 1), "2"], "function_arithmetic")):
            reply = client.post(self.url.removesuffix("echo") + "total", json={"args": args},
                                headers={"Authorization": "Bearer " + self.keys["total"]})
            self.assertEqual((reply.status_code, reply.json["error"]["code"]), (422, code))
            self.assertNotIn("Nexus-Definition-Version", reply.headers)

    def test_key_configuration(self):
        closed = self.client(configured=False)
        self.assertEqual(closed.post(self.url, headers=self.auth).status_code, 403)
        for value in ({"echo": "weak"}, {"unknown": self.keys["echo"]},
                      {"total": self.keys["echo"], "echo": self.keys["echo"]}):
            self.keys_file.write_text(json.dumps(value))
            with self.assertRaisesRegex(RuntimeError, "^Invalid function keys file"):
                self.client()
        self.keys_file.write_text(json.dumps({"total": self.keys["total"]}))
        self.assertEqual(self.client().post(self.url, headers=self.auth).status_code, 403)
        if os.name == "posix":
            self.keys_file.chmod(0o644)
            with self.assertRaisesRegex(RuntimeError, "^Invalid function keys file"):
                self.client()

    def test_manifest_constraints(self):
        path = self.root / "manifest.json"
        base = json.loads(path.read_text())
        for change in ({"definition_version": 0}, {"definition_version": 1 << 63},
                       {"definition_version": True}, {"functions": {}}):
            path.write_text(json.dumps(base | change))
            with self.assertRaisesRegex(RuntimeError, "^Invalid generated project manifest"):
                self.client()


if __name__ == "__main__":
    unittest.main()
