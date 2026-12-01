"""Exercise a generated catalog on a private SQLite fixture with two scopes."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch


TEMPLATES = Path(__file__).resolve().parents[1] / "catalog"
PROJECT = "ab" * 12
URL = f"/v1/projects/{PROJECT}/data/books"
ID_A = "00000000-0000-4000-8000-0000000000aa"
ID_B = "00000000-0000-4000-8000-0000000000bb"
ID_C = "00000000-0000-4000-8000-0000000000cc"


def create_database(path, entries):
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE entries(scope TEXT,id TEXT,body TEXT,PRIMARY KEY(scope,id)) WITHOUT ROWID")
        db.executemany("INSERT INTO entries VALUES (?,?,?)", entries)
        db.commit()
    finally:
        db.close()


class StandaloneCatalog(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in ("app.py", "wire.py"):
            shutil.copyfile(TEMPLATES / name, self.root / name)
        self.keys = {alias: secrets.token_urlsafe(32) for alias in ("catalog", "seller")}
        self.keyfile = self.root / "keys.json"
        self.keyfile.write_text(json.dumps(self.keys))
        self.keyfile.chmod(0o600)
        self.db = self.root / "catalog.sqlite"
        self.manifest = {"format": "nexuscore.flask-catalog.v1", "resource": "books", "project_id": PROJECT,
                         "definition_version": 7, "definition_digest": "11" * 32,
                         "scopes": {"catalog": ["id", "title"], "seller": ["id", "adjustments", "title"]}}
        entries = [("catalog", ID_C, json.dumps({"id": ID_C, "title": "Second"})),
                   ("catalog", ID_A, json.dumps({"id": ID_A, "title": "First"})),
                   ("seller", ID_A, '{"id":"' + ID_A + '","title":"First",'
                    '"adjustments":[0.12345678901234567890123456789,9223372036854775807,1e-5000]}'),
                   ("seller", ID_B, json.dumps({"id": ID_B, "title": "Draft", "adjustments": None}))]
        create_database(self.db, entries)
        self.save_manifest()

    def save_manifest(self):
        self.manifest["catalog_sha256"] = hashlib.sha256(self.db.read_bytes()).hexdigest()
        (self.root / "manifest.json").write_text(json.dumps(self.manifest))

    def app(self, key_file=True):
        with patch.object(sys, "path", [str(self.root), *sys.path]), patch.dict(
                os.environ, {"NEXUS_CATALOG_KEYS_FILE": str(self.keyfile) if key_file else ""}):
            return runpy.run_path(str(self.root / "app.py"))["app"]

    def auth(self, alias):
        return {"Authorization": "Bearer " + self.keys[alias]}

    def test_scoped_detail_and_precise_number_tokens(self):
        client = self.app().test_client()
        public = self.auth("catalog")
        seller = self.auth("seller")
        reply = client.get(URL + "/" + ID_A.upper(), headers=public)
        self.assertEqual(reply.json, {"id": ID_A, "title": "First"})
        self.assertEqual(reply.headers["Nexus-Definition-Version"], "7")
        self.assertEqual(reply.headers["Cache-Control"], "no-store")
        for key, foreign in ((public, ID_B), (seller, ID_C)):
            reply = client.get(URL + "/" + foreign, headers=key)
            self.assertEqual((reply.status_code, reply.json["error"]["code"]), (404, "not_found"))
        raw = client.get(URL + "/" + ID_A + "?fields=adjustments", headers=seller).get_data(as_text=True)
        self.assertEqual(re.sub(r"\s+", "", raw),
                         '{"adjustments":[0.12345678901234567890123456789,9223372036854775807,1e-5000]}')
        self.assertEqual(client.get(URL + "/" + ID_B + "?fields=adjustments", headers=seller).json,
                         {"adjustments": None})

    def test_list_keys_pagination_and_strict_input(self):
        client = self.app().test_client()
        public = self.auth("catalog")
        for params, expected in [
            ("?fields=id", [{"id": ID_A}, {"id": ID_C}]),
            ("?sort=-id&limit=1&fields=title", [{"title": "Second"}]),
            ("?sort=-id&limit=1&offset=1&fields=title", [{"title": "First"}]),
            ("?limit=%2B001&offset=2147483647", []),
        ]:
            self.assertEqual(client.get(URL + params, headers=public).json, expected)
        for route in ("?fields=title,title", "?fields=adjustments", "?fields=title&fields=id", "?limit=0",
                      "?limit=201", "?offset=-1", "?sort=title", "?scope=seller", "?filter.title.eq=First",
                      "/" + ID_A + "?limit=1", "/bad-id"):
            reply = client.get(URL + route, headers=public)
            self.assertEqual((reply.status_code, reply.json["error"]["code"]), (400, "invalid_input"), route)
            self.assertNotIn("Nexus-Definition-Version", reply.headers)

    def test_credentials_and_method_boundaries(self):
        client = self.app().test_client()
        public = self.auth("catalog")
        self.assertEqual(client.get("/healthz").get_json(), {"status": "ok"})
        self.assertEqual(client.get(URL).status_code, 401)
        self.assertEqual(client.get(URL, headers={"Authorization": "Bearer " + secrets.token_hex(24)}).status_code, 403)
        self.assertEqual(client.get(URL.replace(PROJECT, "cd" * 12), headers=public).status_code, 403)
        self.assertEqual(client.get(URL.replace("books", "other"), headers=public).status_code, 403)
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            reply = client.open(URL, method=method, headers=public)
            self.assertEqual((reply.status_code, reply.json["error"]["code"]), (405, "method_not_allowed"))
        self.assertEqual(self.app(key_file=False).test_client().get(URL, headers=public).status_code, 403)

        self.keyfile.write_text(json.dumps({"catalog": self.keys["catalog"], "seller": self.keys["catalog"]}))
        with self.assertRaisesRegex(RuntimeError, "Invalid catalog keys"):
            self.app()
        self.keyfile.write_text(json.dumps(self.keys))
        self.keyfile.chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, "Invalid catalog keys"):
            self.app()

    def test_database_digest_and_open_handle(self):
        client = self.app().test_client()
        self.assertEqual(client.get(URL + "/" + ID_A, headers=self.auth("catalog")).json["title"], "First")
        replacement = self.root / "updated.sqlite"
        create_database(replacement, [("catalog", ID_A, json.dumps({"id": ID_A, "title": "Revised"}))])
        os.replace(replacement, self.db)
        self.assertEqual(client.get(URL + "/" + ID_A, headers=self.auth("catalog")).json["title"], "First")
        with self.assertRaisesRegex(RuntimeError, "verified catalog database"):
            self.app()
        self.save_manifest()
        self.assertEqual(self.app().test_client().get(URL + "/" + ID_A, headers=self.auth("catalog")).json["title"],
                         "Revised")

    def test_corrupt_row_projection_fails_closed(self):
        db = sqlite3.connect(self.db)
        try:
            db.execute("UPDATE entries SET body=? WHERE scope='catalog' AND id=?",
                       (json.dumps({"id": ID_A, "title": "First", "hidden": "private"}), ID_A))
            db.commit()
        finally:
            db.close()
        self.save_manifest()
        reply = self.app().test_client().get(URL, headers=self.auth("catalog"))
        self.assertEqual((reply.status_code, reply.json["error"]["code"]), (503, "catalog_unavailable"))
        self.assertNotIn(b"private", reply.data)

    def traced_client(self):
        reads = []
        connect = sqlite3.connect

        def trace_connection(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(lambda sql: reads.append(sql) if sql.startswith("SELECT id,body") else None)
            return db

        with patch.object(sqlite3, "connect", trace_connection):
            return self.app().test_client(), reads

    def test_warm_cache_requires_current_scope_and_projection(self):
        client, reads = self.traced_client()
        public, seller = self.auth("catalog"), self.auth("seller")
        url = URL + "?fields=id"
        first = client.get(url, headers=public)
        self.assertEqual(first.json, [{"id": ID_A}, {"id": ID_C}])
        again = client.get(url, headers=public)
        self.assertEqual(again.data, first.data)
        self.assertEqual(again.headers["Cache-Control"], "no-store")
        self.assertEqual(len(reads), 1)
        self.assertEqual(client.get(url, headers=seller).json, [{"id": ID_A}, {"id": ID_B}])
        self.assertEqual(client.get(URL + "?fields=title", headers=public).json,
                         [{"title": "First"}, {"title": "Second"}])
        self.assertEqual(client.get(URL + "/" + ID_A + "?fields=id", headers=public).json, {"id": ID_A})
        self.assertEqual(client.get(URL + "/" + ID_A.upper() + "?fields=id", headers=public).json, {"id": ID_A})
        self.assertEqual(len(reads), 4)
        self.assertEqual(client.get(url).status_code, 401)
        self.assertEqual(client.get(url.replace(PROJECT, "cd" * 12), headers=public).status_code, 403)
        self.assertEqual(client.get(URL + "?fields=adjustments", headers=public).status_code, 400)
        self.assertEqual(len(reads), 4)
        for _ in range(2):
            self.assertEqual(client.get(URL + "/" + ID_B, headers=public).status_code, 404)
        self.assertEqual(len(reads), 6)
        self.keyfile.write_text(json.dumps({"seller": self.keys["seller"]}))
        self.assertEqual(self.app().test_client().get(url, headers=public).status_code, 403)

    def test_cache_capacity_and_lru_recency(self):
        client, reads = self.traced_client()

        def page(offset):
            reply = client.get(URL + f"?limit=1&fields=id&offset={offset}", headers=self.auth("catalog"))
            self.assertEqual(reply.status_code, 200)

        for offset in range(64):
            page(offset)
        self.assertEqual(len(reads), 64)
        page(0)
        page(64)
        page(0)
        self.assertEqual(len(reads), 65)
        page(1)
        self.assertEqual(len(reads), 66)

    def test_cache_skips_large_payloads(self):
        db = sqlite3.connect(self.db)
        try:
            db.execute("UPDATE entries SET body=? WHERE scope='catalog' AND id=?",
                       (json.dumps({"id": ID_A, "title": "x" * 32768}), ID_A))
            db.commit()
        finally:
            db.close()
        self.save_manifest()
        client, reads = self.traced_client()
        for _ in range(2):
            reply = client.get(URL + "/" + ID_A, headers=self.auth("catalog"))
            self.assertEqual(reply.status_code, 200)
            self.assertGreater(len(reply.data), 32768)
        self.assertEqual(len(reads), 2)

    def test_threaded_scope_selection(self):
        service = self.app()

        def read(alias):
            with service.test_client() as client:
                reply = client.get(URL + "?fields=id", headers=self.auth(alias))
                return [r["id"] for r in reply.json]

        aliases = ("seller", "catalog") * 16
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(read, aliases))
        for alias, ids in zip(aliases, results):
            self.assertEqual(ids, [ID_A, ID_B] if alias == "seller" else [ID_A, ID_C])


if __name__ == "__main__":
    unittest.main()
