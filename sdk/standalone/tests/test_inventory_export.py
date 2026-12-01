import contextlib
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

STANDALONE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(STANDALONE))
import export_inventory as exporter


PROJECT = "a" * 24
DIGEST = "b" * 64
ITEM_A, ITEM_B = ("00000000-0000-4000-8000-00000000000" + n for n in ("1", "2"))
EDITOR = "inventory-test-editor-credential"
CREDENTIALS = {"west": "independent-west-read-token", "east": "independent-east-read-token"}
SPEC = {
    "resources": [
        {"name": "copies", "fields": [{"name": "count", "type": "integer", "required": True},
                                      {"name": "seller", "type": "text", "required": True}]},
        {"name": "sales", "fields": [{"name": "copy_id", "type": "uuid", "required": True, "references": "copies"},
                                     {"name": "size", "type": "integer", "required": True}]},
    ],
    "policies": {scope: {"copies": {"methods": ["GET"], "fields": ["count"], "match": {"seller": scope}}}
                 for scope in CREDENTIALS},
    "workflows": {"reserve": {"inputs": {"copy": "uuid", "number": "positive_integer"}, "steps": [
        {"name": "claim", "op": "update", "resource": "copies", "id": "$in.copy", "take": {"count": "$in.number"}},
        {"name": "sale", "op": "insert", "resource": "sales", "set": {"copy_id": "$step.claim", "size": "$in.number"}},
    ]}},
}
SCHEMA = {"mode": "production", "release_target": "production", "spec": SPEC, "version": 2, "digest": DIGEST}


def snapshot(item, count):
    return {"format": "nexuscore.catalog-scope.v1", "resource": "copies", "project_id": PROJECT,
            "definition_version": 2, "definition_digest": DIGEST, "fields": ["id", "count"],
            "rows": [{"id": item, "count": count}]}


class InventoryExport(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "inventory"
        self.keys = self.root / "sources.json"
        self.keys.write_text(json.dumps(CREDENTIALS))
        self.keys.chmod(0o600)
        self.views = {CREDENTIALS["east"]: snapshot(ITEM_A, (1 << 63) - 1), CREDENTIALS["west"]: snapshot(ITEM_B, 0)}
        self.revisions = [SCHEMA, SCHEMA]
        self.access = []
        self.refuse_final_authority = False

    def cli(self):
        def request(client, method, path, *args, **kwargs):
            self.assertEqual(method, "GET")
            self.access.append((path, client._token))
            if path == f"/v1/projects/{PROJECT}/keys":
                if client._token != EDITOR or (self.refuse_final_authority and len(self.revisions) == 1):
                    raise exporter.NexusError(403, {"error": {"message": CREDENTIALS["west"]}})
                return [{"id": "test-editor-key-metadata", "role": "editor"}]
            if path == f"/v1/projects/{PROJECT}/schema":
                self.assertEqual(client._token, EDITOR)
                return self.revisions.pop(0)
            self.assertEqual(path, f"/v1/projects/{PROJECT}/catalog/copies/snapshot")
            self.assertEqual(kwargs, {"binary": True, "limit": 8 << 20})
            return json.dumps(self.views[client._token]).encode()

        with patch.object(exporter.NexusClient, "_request", request), \
                patch.dict(os.environ, {"NEXUS_PROJECT_KEY": EDITOR}), contextlib.redirect_stdout(io.StringIO()):
            exporter.main(["--url", "http://127.0.0.1", "--project-id", PROJECT, "--workflow", "reserve",
                           "--sources-file", str(self.keys), "--out", str(self.out)])

    def rejected(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as exit_status:
            self.cli()
        self.assertNotEqual(exit_status.exception.code, 0)
        self.assertEqual(set(self.root.iterdir()), {self.keys})
        for secret in (EDITOR, *CREDENTIALS.values()):
            self.assertNotIn(secret, errors.getvalue())
        return errors.getvalue()

    def test_export_keeps_only_selected_metadata_and_seeded_opening_balances(self):
        self.cli()
        manifest = json.loads((self.out / "manifest.json").read_bytes())
        self.assertEqual(manifest["operation"], "reserve")
        self.assertEqual(manifest["scopes"], ["east", "west"])
        self.assertEqual(manifest["item_input"], "copy")
        self.assertEqual(manifest["take_step"], "claim")
        seed = self.out / "seed.sqlite"
        self.assertEqual(seed.stat().st_mode & 0o777, 0o400)
        self.assertEqual(manifest["seed_sha256"], hashlib.sha256(seed.read_bytes()).hexdigest())
        with contextlib.closing(sqlite3.connect(seed.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("SELECT * FROM meta").fetchall(), [(manifest["dataset_id"],)])
            rows = db.execute("SELECT id,scope,units FROM inventory ORDER BY id").fetchall()
            self.assertEqual(rows, [(ITEM_A, "east", (1 << 63) - 1), (ITEM_B, "west", 0)])
            for table in ("receipts", "reservations"):
                self.assertEqual(db.execute("SELECT count(*) FROM " + table).fetchone(), (0,))
        self.assertEqual([path.rsplit("/", 1)[-1] for path, _ in self.access],
                         ["keys", "schema", "snapshot", "snapshot", "keys", "schema"])
        self.assertEqual({f.name for f in (self.out / "public").iterdir()}, {"index.php"})
        self.assertEqual((self.out / "composer.lock").read_bytes(), (exporter.LARAVEL_TEMPLATES / "composer.lock").read_bytes())
        for f in self.out.rglob("*"):
            self.assertNotIn(f.name, {"catalog.php", "catalog.sqlite", "vendor", ".env"})
            if f.is_file():
                raw = f.read_bytes()
                for secret in (EDITOR, *CREDENTIALS.values(), "test-editor-key-metadata"):
                    self.assertNotIn(secret.encode(), raw)
        self.assertTrue(os.access(self.out / "artisan", os.X_OK))
        self.assertTrue(os.access(self.out / "bin/init-inventory.php", os.X_OK))
        self.assertTrue((self.out / "storage/framework/cache/data").is_dir())

    def test_stock_values_and_grant_projection_must_be_exact(self):
        for value in (True, "1", -1, 1 << 63, 1.0, None):
            with self.subTest(stock=value):
                self.revisions = [SCHEMA, SCHEMA]
                self.views[CREDENTIALS["west"]]["rows"][0]["count"] = value
                self.rejected()
        self.revisions = [SCHEMA, SCHEMA]
        view = self.views[CREDENTIALS["west"]]
        view["fields"].append("seller")
        view["rows"][0] = {"id": ITEM_B, "count": 1, "seller": "west"}
        self.assertIn("exactly", self.rejected())

    def test_overlapping_scopes_never_publish_duplicate_stock(self):
        self.views[CREDENTIALS["west"]] = snapshot(ITEM_A, 4)
        self.assertIn("exactly one scope", self.rejected())

    def test_revision_or_authority_change_during_capture_aborts_publication(self):
        self.views[CREDENTIALS["west"]]["definition_version"] = 3
        self.assertIn("revision", self.rejected())
        self.views[CREDENTIALS["west"]]["definition_version"] = 2
        self.revisions = [SCHEMA, {**deepcopy(SCHEMA), "version": 3}]
        self.assertIn("changed during capture", self.rejected())
        self.refuse_final_authority = True
        self.revisions = [SCHEMA, SCHEMA]
        self.assertIn("HTTP 403", self.rejected())

    def test_existing_release_is_preserved_before_any_source_read(self):
        self.out.mkdir()
        marker = self.out / "saved"
        marker.write_text("existing")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.cli()
        self.assertEqual(marker.read_text(), "existing")
        self.assertEqual(self.access, [])

    def test_database_relationships_bind_receipt_to_exact_reservation_and_seller(self):
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(exporter.SEED_SCHEMA)
            db.execute("INSERT INTO inventory VALUES(?,?,?)", (ITEM_A, "east", 2))
            row = ("sale-id", ITEM_A, 1, "buyer_a", "east")
            db.execute("INSERT INTO reservations VALUES(?,?,?,?,?)", row)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO reservations VALUES(?,?,?,?,?)", ("other", ITEM_A, 1, "buyer_a", "west"))
            receipt = ["buyer_a", "request", "east", ITEM_A, 1, "sale-id"]
            for index, value in ((0, "buyer_b"), (2, "west"), (3, ITEM_B), (4, 2)):
                changed = list(receipt)
                changed[index] = value
                with self.subTest(index=index), self.assertRaises(sqlite3.IntegrityError):
                    db.execute("INSERT INTO receipts VALUES(?,?,?,?,?,?)", changed)
            db.execute("INSERT INTO receipts VALUES(?,?,?,?,?,?)", receipt)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE inventory SET units=-1 WHERE id=?", (ITEM_A,))


if __name__ == "__main__":
    unittest.main()
