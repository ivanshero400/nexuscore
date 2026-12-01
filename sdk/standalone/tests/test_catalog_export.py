import contextlib
import copy
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

STANDALONE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(STANDALONE))
import export_catalog as exporter


PROJECT = "a" * 24
RESOURCE = "books"
ROW = "00000000-0000-4000-8000-000000000001"
BOOK = {"id": ROW, "title": "library and كتاب", "meta": {"number": 5, "number_text": "1E+2"}}
SNAPSHOT = {"format": "nexuscore.catalog-scope.v1", "project_id": PROJECT, "resource": RESOURCE,
            "definition_version": 2, "definition_digest": "f" * 64,
            "fields": ["id", "title", "meta"], "rows": [BOOK]}
DECIMAL = "12345678901234567890.012345678901234567890000"
PUBLIC, SELLER = "source-secret-for-catalog-test", "other-source-secret-for-catalog-test"


@contextlib.contextmanager
def origin(handler):
    with HTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


class CatalogExport(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.keys = self.root / "sources.json"
        self.keys.write_text(json.dumps({"public": PUBLIC, "seller": SELLER}), encoding="utf-8")
        self.keys.chmod(0o600)
        self.out = self.root / "service"

    def test_live_credential_projection_and_exact_numeric_json(self):
        observed = []

        class Reply(BaseHTTPRequestHandler):
            def do_GET(self):
                auth = self.headers["Authorization"]
                observed.append((self.path, auth))
                doc = copy.deepcopy(SNAPSHOT)
                if auth == "Bearer " + SELLER:
                    doc["fields"].append("seller_note")
                    doc["rows"][0]["seller_note"] = "only for this seller"
                raw = json.dumps(doc).replace('"number": 5', '"number": ' + DECIMAL)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(raw.encode("utf-8"))

            def log_message(self, *_):
                pass

        php = self.root / "php-service"
        explicit_flask = self.root / "flask-service"
        with origin(Reply) as url, contextlib.redirect_stdout(io.StringIO()):
            args = ["--url", url, "--project-id", PROJECT, "--resource", RESOURCE,
                    "--sources-file", str(self.keys)]
            exporter.main([*args, "--out", str(self.out)])
            exporter.main([*args, "--target", "flask", "--out", str(explicit_flask)])
            exporter.main([*args, "--target", "php", "--out", str(php)])
        path = f"/v1/projects/{PROJECT}/catalog/books/snapshot"
        self.assertEqual(observed, [(path, "Bearer " + PUBLIC), (path, "Bearer " + SELLER)] * 3)
        self.assertEqual({p.name for p in self.out.iterdir()},
                         {"README.md", "app.py", "wire.py", "manifest.json", "requirements.txt", "catalog.sqlite"})
        self.assertEqual({p.name: p.read_bytes() for p in self.out.iterdir()},
                         {p.name: p.read_bytes() for p in explicit_flask.iterdir()})
        self.assertEqual({f.relative_to(php).as_posix() for f in php.rglob("*") if f.is_file()},
                         {"README.md", "public/index.php", "catalog.php", "catalog.sqlite", "manifest.json"})
        for project in (self.out, php):
            for file in project.rglob("*"):
                if file.is_file():
                    raw = file.read_bytes()
                    for token in (PUBLIC, SELLER):
                        self.assertNotIn(token.encode(), raw)
        manifest = json.loads((self.out / "manifest.json").read_text())
        self.assertEqual(manifest["format"], "nexuscore.flask-catalog.v1")
        self.assertEqual(json.loads((php / "manifest.json").read_text()),
                         {**manifest, "format": "nexuscore.php-catalog.v1"})
        database = self.out / "catalog.sqlite"
        self.assertEqual(database.read_bytes(), (php / "catalog.sqlite").read_bytes())
        self.assertEqual(manifest["catalog_sha256"], hashlib.sha256(database.read_bytes()).hexdigest())
        with contextlib.closing(sqlite3.connect(database)) as db:
            rows = dict(db.execute("SELECT scope,body FROM entries"))
        self.assertEqual(set(rows), {"public", "seller"})
        for body in rows.values():
            self.assertIn('"number":' + DECIMAL, body)
            self.assertIn('"number_text":"1E+2"', body)
        self.assertNotIn("seller_note", json.loads(rows["public"]))
        self.assertEqual(json.loads(rows["seller"])["seller_note"], "only for this seller")

    def test_php_template_failure_preserves_other_exports(self):
        existing = self.root / "existing"
        existing.mkdir()
        marker = existing / "marker"
        marker.write_bytes(b"original")
        sources = exporter.read_sources(self.keys)
        with patch.object(exporter.NexusClient, "catalog_snapshot", return_value=json.dumps(SNAPSHOT).encode()) as fetch:
            with self.assertRaisesRegex(exporter.ExportError, "already exists"):
                exporter.export("http://127.0.0.1", PROJECT, RESOURCE, sources, existing, target="php")
            with self.assertRaisesRegex(exporter.ExportError, "supported"):
                exporter.export("http://127.0.0.1", PROJECT, RESOURCE, sources, self.out, target="unknown")
            fetch.assert_not_called()
            with patch.object(exporter, "PHP_TEMPLATES", self.root / "missing-templates"):
                with self.assertRaises(FileNotFoundError):
                    exporter.export("http://127.0.0.1", PROJECT, RESOURCE, sources, self.out, target="php")
            self.assertEqual(fetch.call_count, len(sources))
        self.assertEqual(marker.read_bytes(), b"original")
        self.assertEqual(set(self.root.iterdir()), {existing, self.keys})

    def test_laravel_bundle_matches_flask_scopes_and_only_publishes_front_controller(self):
        laravel = self.root / "laravel-service"
        with patch.object(exporter.NexusClient, "catalog_snapshot", return_value=json.dumps(SNAPSHOT).encode()):
            exporter.export("http://127.0.0.1", PROJECT, RESOURCE, exporter.read_sources(self.keys), self.out)
            with contextlib.redirect_stdout(io.StringIO()):
                exporter.main(["--target", "laravel", "--url", "http://127.0.0.1", "--project-id", PROJECT,
                               "--resource", RESOURCE, "--sources-file", str(self.keys), "--out", str(laravel)])
        expected = {"README.md", "manifest.json", "catalog.sqlite", "catalog.php", "public/index.php",
                    "composer.json", "composer.lock", "artisan", "bootstrap/app.php", "bootstrap/providers.php",
                    "config/cache.php", "routes/catalog.php", "app/Http/Controllers/CatalogController.php"}
        self.assertEqual({f.relative_to(laravel).as_posix() for f in laravel.rglob("*") if f.is_file()}, expected)
        self.assertEqual(list((laravel / "public").iterdir()), [laravel / "public/index.php"])
        self.assertTrue(os.access(laravel / "artisan", os.X_OK))
        for directory in ("bootstrap/cache", "storage/framework/cache/data", "storage/framework/sessions",
                          "storage/framework/views", "storage/logs", "resources/views"):
            self.assertTrue((laravel / directory).is_dir())
            self.assertEqual(list((laravel / directory).iterdir()), [])
        flask_manifest = json.loads((self.out / "manifest.json").read_text())
        self.assertEqual(json.loads((laravel / "manifest.json").read_text()),
                         {**flask_manifest, "format": "nexuscore.laravel-catalog.v1"})
        self.assertEqual((self.out / "catalog.sqlite").read_bytes(), (laravel / "catalog.sqlite").read_bytes())
        for name in expected:
            raw = (laravel / name).read_bytes()
            for token in (PUBLIC, SELLER):
                self.assertNotIn(token.encode(), raw)

    def test_laravel_missing_lock_aborts_publication(self):
        copyfile = exporter.shutil.copyfile

        def missing_lock(source, output):
            if source.name == "composer.lock":
                raise FileNotFoundError(source.name)
            return copyfile(source, output)

        with patch.object(exporter.shutil, "copyfile", side_effect=missing_lock), \
             patch.object(exporter.NexusClient, "catalog_snapshot", return_value=json.dumps(SNAPSHOT).encode()):
            with self.assertRaisesRegex(FileNotFoundError, "composer.lock"):
                exporter.export("http://127.0.0.1", PROJECT, RESOURCE, exporter.read_sources(self.keys),
                                self.out, target="laravel")
        self.assertEqual(set(self.root.iterdir()), {self.keys})

    def test_invalid_source_file(self):
        self.keys.chmod(0o644)
        with self.assertRaises(exporter.ExportError):
            exporter.read_sources(self.keys)
        self.keys.chmod(0o600)
        for payload in ('{}', '{"s":"a","s":"b"}', '{"s":"same","t":"same"}',
                        '{"s":{"token":"value"}}', '{"s":2}', '{"unusable scope":"value"}'):
            self.keys.write_text(payload)
            with self.subTest(raw=payload), self.assertRaises(exporter.ExportError):
                exporter.read_sources(self.keys)
        if os.name == "posix":
            link = self.root / "symlink"
            link.symlink_to(self.keys)
            with self.assertRaises(OSError):
                exporter.read_sources(link)

    def test_invalid_snapshot_contract_and_revision(self):
        cases = [
            {"project_id": "0" * 24}, {"resource": "orders"}, {"definition_version": "2"},
            {"definition_version": True}, {"definition_digest": "bad"}, {"format": "other"},
            {"fields": ["title"]}, {"fields": ["id", "id"]}, {"fields": ["id", 1]},
            {"rows": [{**BOOK, "private_note": "extra data"}]}, {"rows": [BOOK, BOOK]},
            {"rows": [{**BOOK, "id": "not-an-id"}]}, {"rows": [{**BOOK, "id": None}]},
            {"rows": [{"id": ROW}]}, {"rows": {}}, {"future_policy_field": {}},
        ]
        for update in cases:
            with self.subTest(update=update), self.assertRaises(exporter.ExportError):
                exporter.parse_snapshot(json.dumps({**SNAPSHOT, **update}).encode(), PROJECT, RESOURCE)
        raw = json.dumps(SNAPSHOT).replace('"number": 5', '"number": 5, "number": 6')
        with self.assertRaises(exporter.ExportError):
            exporter.parse_snapshot(raw.encode(), PROJECT, RESOURCE)
        # The first scope has already reached the database before the second revision is detected.
        changed = {**SNAPSHOT, "definition_digest": "0" * 64}
        with patch.object(exporter.NexusClient, "catalog_snapshot",
                          side_effect=[json.dumps(s).encode() for s in (SNAPSHOT, changed)]):
            with self.assertRaisesRegex(exporter.ExportError, "changed between scopes"):
                exporter.export("http://127.0.0.1", PROJECT, RESOURCE, exporter.read_sources(self.keys), self.out)
        self.assertEqual(set(self.root.iterdir()), {self.keys})
        self.out.mkdir()
        with patch.object(exporter.NexusClient, "catalog_snapshot") as request:
            with self.assertRaisesRegex(exporter.ExportError, "already exists"):
                exporter.export("http://127.0.0.1", PROJECT, RESOURCE, exporter.read_sources(self.keys), self.out)
            request.assert_not_called()
        self.assertTrue(self.out.is_dir())

    def test_reports_unsupported_policy_without_exposing_source_error_text(self):
        rejected = exporter.NexusError(409, {"error": {"code": "catalog_unsupported_policy", "message": SELLER}})
        with patch.object(exporter.NexusClient, "catalog_snapshot", side_effect=rejected):
            with self.assertRaises(exporter.ExportError) as failure:
                exporter.export("http://127.0.0.1", PROJECT, RESOURCE, exporter.read_sources(self.keys), self.out)
        self.assertIn("catalog_unsupported_policy", str(failure.exception))
        self.assertNotIn(SELLER, str(failure.exception))
        self.assertEqual(set(self.root.iterdir()), {self.keys})

    def test_numeric_tokens_retain_scale_and_exponents(self):
        raw = '{"exact":' + DECIMAL + ',"values":[-0,1E+99999,1e-9000,["123",true,null]]}'
        self.assertEqual(exporter.wire.dumps(exporter.wire.loads(raw)), raw)
        with self.assertRaises(ValueError):
            exporter.wire.loads('{"value":NaN}')


if __name__ == "__main__":
    unittest.main()
