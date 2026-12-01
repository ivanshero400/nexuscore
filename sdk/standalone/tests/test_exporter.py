"""Frozen schema and exclusive directory publication checks for the CLI."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import export_flask as exporter


PROJECT = "a" * 24


def frozen_schema():
    return {
        "version": 3, "mode": "production", "release_target": "staging", "digest": "e" * 64,
        "spec": {
            "resources": [{"name": "private_resource_sentinel", "fields": []}],
            "functions": {"quote": {"arity": 2, "expression": "arg0 * arg1"},
                          "other": {"module": "omitted_module_sentinel", "arity": 0}},
        },
    }


class ExporterTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.out = self.root / "export"

    def test_saved_full_schema_minimizes_output(self):
        schema = self.root / "saved.json"
        schema.write_text(json.dumps(frozen_schema()), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            exporter.main(["--schema", str(schema), "--project-id", PROJECT, "--function", "quote",
                           "--out", str(self.out)])
        expected_files = {"README.md", "app.py", "formula.py", "manifest.json", "requirements.txt"}
        self.assertEqual({p.name for p in self.out.iterdir()}, expected_files)
        self.assertEqual((self.out / "requirements.txt").read_text(), "Flask==3.1.3\n")
        manifest = json.loads((self.out / "manifest.json").read_text())
        self.assertEqual(manifest, {
            "format": "nexuscore.flask-functions.v1", "project_id": PROJECT, "definition_version": 3,
            "definition_digest": "e" * 64, "functions": {"quote": {"arity": 2, "expression": "arg0 * arg1"}},
        })
        for p in self.out.iterdir():
            self.assertNotIn(b"private_resource_sentinel", p.read_bytes())
            self.assertNotIn(b"omitted_module_sentinel", p.read_bytes())

    def test_reject_incomplete_unsupported_and_ambiguous_input(self):
        valid = frozen_schema()
        cases = [
            {**valid, "mode": "development"}, {**valid, "project_id": "b" * 24},
            {**valid, "version": True}, {**valid, "digest": "f"}, {**valid, "spec": {}},
        ]
        for definition in ({}, {"arity": 2, "expression": "arg0", "option": True},
                           {"arity": 2, "module": "omitted"}, {"arity": 1, "expression": "arg1"},
                           {"arity": True, "expression": "0"}):
            schema = deepcopy(valid)
            schema["spec"]["functions"]["quote"] = definition
            cases.append(schema)
        for schema in cases:
            with self.subTest(schema=schema), self.assertRaises(exporter.ExportError):
                exporter.manifest_from(schema, PROJECT, ["quote"])
        valid["spec"]["functions"]["fee"] = {"arity": 0, "expression": "0"}
        selected = exporter.manifest_from(valid, PROJECT, ["quote", "fee"])["functions"]
        self.assertEqual(set(selected), {"quote", "fee"})
        for names in ([], ["quote", "missing"], ["quote", "quote"]):
            with self.subTest(names=names), self.assertRaises(exporter.ExportError):
                exporter.manifest_from(valid, PROJECT, names)
        path = self.root / "ambiguous.json"
        for raw in ('{"version":1,"version":3}', '{"value":NaN}'):
            path.write_text(raw, encoding="utf-8")
            with self.assertRaises(exporter.ExportError):
                exporter.read_schema(path)

    def test_exclusive_publish_and_cleanup_on_copy_error(self):
        source = self.root / "source"
        source.mkdir()
        self.out.mkdir()
        with self.assertRaises(FileExistsError):
            exporter.publish_directory(source, self.out)
        self.assertTrue(source.is_dir())
        self.out.rmdir()
        manifest = exporter.manifest_from(frozen_schema(), PROJECT, ["quote"])
        with patch.object(exporter.shutil, "copyfile", side_effect=OSError("copy error")):
            with self.assertRaises(OSError):
                exporter.write_export(manifest, self.out)
        self.assertEqual(list(self.root.iterdir()), [source])

        def publish():
            try:
                exporter.write_export(manifest, self.out)
                return "created"
            except (FileExistsError, exporter.ExportError):
                return "exists"

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(lambda _: publish(), (1, 2)), ("created", "exists"))
        self.assertEqual({p.name for p in self.root.iterdir()}, {"source", "export"})
        self.assertEqual(json.loads((self.out / "manifest.json").read_text()), manifest)

    def test_live_reads_project_schema_and_keeps_key_out_of_export(self):
        expected_key = "local-fixture-editor-sentinel"
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append((self.path, self.headers.get("Authorization")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(frozen_schema()).encode())

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
            thread.start()
            try:
                with patch.dict(os.environ, NEXUS_PROJECT_KEY=expected_key), contextlib.redirect_stdout(io.StringIO()):
                    exporter.main(["--url", f"http://127.0.0.1:{server.server_port}", "--project-id", PROJECT,
                                   "--function", "quote", "--out", str(self.out)])
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(received, [(f"/v1/projects/{PROJECT}/schema", "Bearer " + expected_key)])
        for path in self.out.iterdir():
            self.assertNotIn(expected_key.encode(), path.read_bytes())


if __name__ == "__main__":
    unittest.main()
