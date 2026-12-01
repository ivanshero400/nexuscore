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
FENCE_ID = "c" * 32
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
        self.fence = {"active": False, "generation": 0, "definition_version": 0, "definition_digest": "", "fence_id": ""}
        self.during_snapshot = None
        self.refuse_acquire = False
        self.drop_acquire_reply = False
        self.snapshot_fence_overrides = {}
        self.previous_handoff = None
        self.continuity_response = None

    def cli(self, *options):
        def request(client, method, path, *args, **kwargs):
            self.access.append((path, client._token))
            if path == f"/v1/projects/{PROJECT}/write-fence/continuity":
                self.assertEqual((method, client._token, kwargs), ("GET", EDITOR, {"binary": True, "limit": 65536}))
                if isinstance(self.continuity_response, exporter.NexusError):
                    raise self.continuity_response
                return self.continuity_response
            if path == f"/v1/projects/{PROJECT}/write-fence":
                self.assertEqual(client._token, EDITOR)
                if method == "PUT":
                    self.assertEqual(args, ({"expected_generation": self.fence["generation"], "active": True,
                                             "definition_version": 2, "definition_digest": DIGEST},))
                    if self.refuse_acquire:
                        raise exporter.NexusError(409, {"error": {"code": "fence_conflict", "message": EDITOR}})
                    self.assertFalse(self.fence["active"])
                    self.fence = {"active": True, "generation": self.fence["generation"] + 1,
                                  "definition_version": 2, "definition_digest": DIGEST, "fence_id": FENCE_ID}
                    if self.drop_acquire_reply:
                        raise exporter.NexusError(502, {"code": "invalid_upstream_response"})
                else:
                    self.assertEqual(method, "GET")
                return self.fence.copy()
            self.assertEqual(method, "GET")
            if path == f"/v1/projects/{PROJECT}/keys":
                if client._token != EDITOR or (self.refuse_final_authority and len(self.revisions) == 1):
                    raise exporter.NexusError(403, {"error": {"message": CREDENTIALS["west"]}})
                return [{"id": "test-editor-key-metadata", "role": "editor"}]
            if path == f"/v1/projects/{PROJECT}/schema":
                self.assertEqual(client._token, EDITOR)
                return self.revisions.pop(0)
            self.assertEqual(path, f"/v1/projects/{PROJECT}/catalog/copies/snapshot")
            view = self.views[client._token].copy()
            if options:
                query = kwargs.pop("query")
                self.assertEqual(set(query), {"fence_generation", "fence_id"})
                self.assertEqual(query["fence_id"], FENCE_ID)
                reported = self.snapshot_fence_overrides.get(client._token,
                                                              {"generation": query["fence_generation"],
                                                               "fence_id": query["fence_id"]})
                if reported is not None:
                    view["write_fence"] = reported
            self.assertEqual(kwargs, {"binary": True, "limit": 8 << 20})
            if self.during_snapshot is not None:
                self.during_snapshot(client._token)
            return json.dumps(view).encode()

        with patch.object(exporter.NexusClient, "_request", request), \
                patch.dict(os.environ, {"NEXUS_PROJECT_KEY": EDITOR}), contextlib.redirect_stdout(io.StringIO()):
            exporter.main(["--url", "http://127.0.0.1", "--project-id", PROJECT, "--workflow", "reserve",
                           "--sources-file", str(self.keys), "--out", str(self.out), *options])

    def rejected(self, *options):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as exit_status:
            self.cli(*options)
        self.assertNotEqual(exit_status.exception.code, 0)
        self.assertEqual(set(self.root.iterdir()), {self.keys} if self.previous_handoff is None
                         else {self.keys, self.previous_handoff})
        for secret in (EDITOR, *CREDENTIALS.values()):
            self.assertNotIn(secret, errors.getvalue())
        return errors.getvalue()

    def previous_capture(self, format_version=1):
        self.fence = {"active": True, "generation": 9, "fence_id": FENCE_ID,
                      "definition_version": 3, "definition_digest": DIGEST}
        self.revisions = [{**SCHEMA, "version": 3} for _ in range(2)]
        for view in self.views.values():
            view["definition_version"] = 3
        source = {"format": f"nexuscore.inventory-handoff.v{format_version}", "project_id": PROJECT,
                  "generation": 8, "fence_id": "4" * 32, "definition_version": 2,
                  "definition_digest": "5" * 64, "dataset_id": "6" * 64, "seed_sha256": "7" * 64}
        keys = ("generation", "fence_id", "definition_version", "definition_digest")
        if format_version == 2:
            source["continuity"] = {"project_id": PROJECT, **{k: source[k] for k in keys},
                                    "previous_generation": 7, "previous_fence_id": "2" * 32,
                                    "previous_definition_version": 1, "previous_definition_digest": "3" * 64,
                                    "release_sha256": "1" * 64}
        self.previous_handoff = self.root / "previous.json"
        self.previous_handoff.write_text(json.dumps(source))
        self.previous_handoff.chmod(0o600)
        proof = {"project_id": PROJECT, **{k: self.fence[k] for k in keys},
                 **{"previous_" + k: source[k] for k in keys}, "release_sha256": "8" * 64}
        self.continuity_response = json.dumps(proof).encode()
        options = ("--previous-handoff", str(self.previous_handoff), "--fence-generation", "9", "--fence-id", FENCE_ID)
        return options, proof

    def test_signed_transition_embeds_current_editors_receipt(self):
        options, native = self.previous_capture()
        self.cli(*options)
        handoff = json.loads((self.out / "handoff.json").read_bytes())
        self.assertEqual(handoff["format"], "nexuscore.inventory-handoff.v2")
        self.assertEqual(handoff["continuity"], native)
        self.assertEqual(handoff["seed_sha256"], hashlib.sha256((self.out / "seed.sqlite").read_bytes()).hexdigest())
        self.assertNotEqual(handoff["dataset_id"], "6" * 64)
        self.assertEqual((self.out / "handoff.json").stat().st_mode & 0o777, 0o600)

    def test_signed_transition_accepts_a_previous_continuity_receipt(self):
        options, native = self.previous_capture(2)
        self.cli(*options)
        handoff = json.loads((self.out / "handoff.json").read_bytes())
        self.assertEqual(handoff["continuity"], native)

    def test_previous_handoff_requires_explicit_target_and_a_valid_old_receipt(self):
        options, _ = self.previous_capture(2)
        for flags in (options[:2], (*options[:2], "--acquire-fence"), (*options[:3], "10", *options[4:])):
            with self.subTest(flags=flags):
                self.rejected(*flags)
                self.assertFalse(self.access)
        old = json.loads(self.previous_handoff.read_bytes())
        old["continuity"]["generation"] = old["generation"] + 1
        self.previous_handoff.write_text(json.dumps(old))
        self.assertIn("Invalid predecessor", self.rejected(*options))
        self.assertFalse(self.access)

    def test_signed_transition_refuses_wrong_predecessor_target_or_absent_proof(self):
        options, native = self.previous_capture()
        variants = (({"previous_fence_id": "9" * 32}, "must match both"),
                    ({"previous_definition_digest": "0" * 64}, "must match both"),
                    ({"fence_id": "9" * 32}, "must match both"), ({"release_sha256": "invalid"}, "HTTP 502"),
                    ({"generation": 10}, "HTTP 502"), ({"previous_definition_version": True}, "HTTP 502"),
                    ({"project_id": "f" * 24}, "HTTP 502"), ({"unexpected": EDITOR}, "HTTP 502"))
        for mismatch, expected in variants:
            with self.subTest(fields=list(mismatch)):
                self.revisions = [{**SCHEMA, "version": 3} for _ in range(2)]
                self.continuity_response = json.dumps({**native, **mismatch}).encode()
                self.assertIn(expected, self.rejected(*options))
        duplicate = ('{"generation":9,' + json.dumps(native)[1:]).encode()
        for response, status in ((duplicate, 502), (exporter.NexusError(404, {"error": EDITOR}), 404)):
            self.revisions = [{**SCHEMA, "version": 3} for _ in range(2)]
            self.continuity_response = response
            self.assertIn(f"HTTP {status}", self.rejected(*options))

    def test_signed_transition_refuses_reused_dataset_and_retired_target(self):
        options, _ = self.previous_capture()
        with patch.object(exporter.secrets, "token_hex", return_value="6" * 64):
            self.assertIn("new dataset", self.rejected(*options))
        self.revisions = [{**SCHEMA, "version": 3} for _ in range(2)]
        self.during_snapshot = lambda key: self.fence.update(fence_id="9" * 32)
        self.assertIn("active write fence", self.rejected(*options))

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
        self.assertFalse((self.out / "handoff.json").exists())
        self.assertEqual((self.out / "composer.lock").read_bytes(), (exporter.LARAVEL_TEMPLATES / "composer.lock").read_bytes())
        for f in self.out.rglob("*"):
            self.assertNotIn(f.name, {"catalog.php", "catalog.sqlite", "vendor", ".env"})
            if f.is_file():
                raw = f.read_bytes()
                for secret in (EDITOR, *CREDENTIALS.values(), "test-editor-key-metadata"):
                    self.assertNotIn(secret.encode(), raw)
        self.assertTrue(os.access(self.out / "artisan", os.X_OK))
        self.assertTrue(os.access(self.out / "bin/init-inventory.php", os.X_OK))
        for name in ("migrate-inventory.py", "ledger_backup.py", "ledger_verify.py", "inventory-schema-v1.sql"):
            self.assertEqual((self.out / "bin" / name).read_bytes(),
                             (exporter.INVENTORY_TEMPLATES / "bin" / name).read_bytes())
        self.assertTrue((self.out / "storage/framework/cache/data").is_dir())

    def test_acquire_binds_generation_to_exact_seed_and_never_reopens_source(self):
        self.fence["generation"] = 8
        self.cli("--acquire-fence")
        self.assertTrue(self.fence["active"])
        self.assertEqual(self.fence["generation"], 9)
        handoff = json.loads((self.out / "handoff.json").read_bytes())
        manifest = json.loads((self.out / "manifest.json").read_bytes())
        self.assertEqual(handoff, {"format": "nexuscore.inventory-handoff.v1", "generation": 9, "fence_id": FENCE_ID,
                                   "definition_digest": DIGEST, "definition_version": 2, "project_id": PROJECT,
                                   "dataset_id": manifest["dataset_id"],
                                   "seed_sha256": hashlib.sha256((self.out / "seed.sqlite").read_bytes()).hexdigest()})
        self.assertEqual([path.rsplit("/", 1)[-1] for path, _ in self.access],
                         ["keys", "schema", "write-fence", "write-fence", "snapshot", "snapshot",
                          "keys", "schema", "write-fence"])

    def test_resume_after_scoped_capture_fails(self):
        self.views[CREDENTIALS["west"]]["rows"][0]["count"] = -1
        self.assertIn("stock", self.rejected("--acquire-fence"))
        self.assertTrue(self.fence["active"])
        self.assertEqual(self.fence["generation"], 1)
        self.revisions = [SCHEMA, SCHEMA]
        self.assertIn("already fenced", self.rejected("--acquire-fence"))
        self.views[CREDENTIALS["west"]] = snapshot(ITEM_B, 5)
        self.revisions = [SCHEMA, SCHEMA]
        self.cli("--fence-generation", "1", "--fence-id", FENCE_ID)
        self.assertEqual(json.loads((self.out / "handoff.json").read_bytes())["generation"], 1)
        self.assertTrue(self.fence["active"])

    def test_intervening_release_and_reacquire_aborts_publication(self):
        def replace_between_scopes(key):
            if key == CREDENTIALS["east"]:
                self.fence["generation"] += 2

        self.during_snapshot = replace_between_scopes
        self.assertIn("selected generation", self.rejected("--acquire-fence"))
        self.assertTrue(self.fence["active"])
        self.assertEqual(self.fence["generation"], 3)

    def test_rejected_compare_and_set_stops_before_any_scope_reads(self):
        self.refuse_acquire = True
        self.assertIn("HTTP 409", self.rejected("--acquire-fence"))
        self.assertFalse(any(path.endswith("/snapshot") for path, _ in self.access))

    def test_independent_acquisition_at_same_generation_aborts_publication(self):
        def switch_to_fork(key):
            if key == CREDENTIALS["east"]:
                self.fence["fence_id"] = "9" * 32
        self.during_snapshot = switch_to_fork
        self.assertIn("fence ID", self.rejected("--acquire-fence"))
        self.assertEqual(self.fence["generation"], 1)

    def test_scoped_snapshot_must_report_editor_selected_fence(self):
        state = {"active": True, "generation": 1, "definition_version": 2,
                 "definition_digest": DIGEST, "fence_id": FENCE_ID}
        for echo in (None, {}, {"generation": 1, "fence_id": "d" * 32}, {"generation": 3, "fence_id": FENCE_ID},
                     {"generation": "1", "fence_id": FENCE_ID}, {"generation": True, "fence_id": FENCE_ID}):
            with self.subTest(echo=echo):
                self.revisions = [SCHEMA, SCHEMA]
                self.fence = state.copy()
                self.snapshot_fence_overrides[CREDENTIALS["west"]] = echo
                self.assertIn("Scoped stock snapshot", self.rejected("--fence-generation", "1", "--fence-id", FENCE_ID))

    def test_resume_requires_both_identifiers_before_source_access(self):
        for options in (("--fence-generation", "1"), ("--fence-id", FENCE_ID),
                        ("--fence-generation", "1", "--fence-id", ""), ("--acquire-fence", "--fence-id", FENCE_ID)):
            with self.subTest(options=options):
                self.rejected(*options)
                self.assertEqual(self.access, [])

    def test_lost_acquire_reply_requires_deliberate_resume(self):
        self.drop_acquire_reply = True
        self.assertIn("HTTP 502", self.rejected("--acquire-fence"))
        self.assertFalse(any(path.endswith("/snapshot") for path, _ in self.access))
        self.revisions = [SCHEMA, SCHEMA]
        self.assertIn("already fenced", self.rejected("--acquire-fence"))
        self.revisions = [SCHEMA, SCHEMA]
        self.cli("--fence-generation", str(self.fence["generation"]), "--fence-id", self.fence["fence_id"])
        self.assertTrue(self.fence["active"])
        self.assertEqual(json.loads((self.out / "handoff.json").read_bytes())["generation"], 1)

    def test_missing_read_credential_prevents_fencing(self):
        for invalid in ({"east": ""}, {}, {"east": None}):
            with self.subTest(invalid=invalid):
                self.keys.write_text(json.dumps(invalid))
                self.rejected("--acquire-fence")
                self.assertEqual(self.access, [])
                self.assertFalse(self.fence["active"])

    def test_fence_generation_must_be_active_and_match_frozen_definition(self):
        state = {"active": True, "generation": 5, "definition_version": 2, "definition_digest": DIGEST, "fence_id": FENCE_ID}
        for mismatch in ({"generation": 7}, {"active": False}, {"generation": True}, {"definition_version": 1},
                         {"definition_digest": "3" * 64}, {"active": 1}, {"fence_id": ""}, {"fence_id": "3" * 32}):
            with self.subTest(mismatch=mismatch):
                self.access.clear()
                self.revisions = [SCHEMA, SCHEMA]
                self.fence = {**state, **mismatch}
                self.assertIn("fence", self.rejected("--fence-generation", "5", "--fence-id", FENCE_ID))
                self.assertFalse(any(path.endswith("/snapshot") for path, _ in self.access))

    def test_sdk_requires_bounded_compare_and_set_fields_before_http(self):
        client = exporter.NexusClient("http://127.0.0.1", PROJECT, EDITOR)
        with patch.object(client, "_request") as http:
            for index, value in ((0, -1), (0, True), (0, 1 << 63), (1, "true"), (2, 0), (2, True),
                                 (3, "F" * 64), (3, 23)):
                with self.subTest(index=index, value=value), self.assertRaises(ValueError):
                    args = [0, True, 2, DIGEST]
                    args[index] = value
                    client.set_write_fence(*args)
            for active, fence_id in ((False, None), (False, ""), (False, "C" * 32), (True, FENCE_ID)):
                with self.subTest(active=active, fence_id=fence_id), self.assertRaises(ValueError):
                    client.set_write_fence(7, active, 2, DIGEST, fence_id)
            for generation, fence_id in ((None, FENCE_ID), (1, None), (True, FENCE_ID), (1, "C" * 32)):
                with self.subTest(generation=generation, fence_id=fence_id), self.assertRaises(ValueError):
                    client.catalog_snapshot("copies", fence_generation=generation, fence_id=fence_id)
            http.assert_not_called()
            client.set_write_fence(7, False, 2, DIGEST, FENCE_ID)
            http.assert_called_once_with("PUT", f"/v1/projects/{PROJECT}/write-fence",
                                         {"expected_generation": 7, "active": False,
                                          "definition_version": 2, "definition_digest": DIGEST, "fence_id": FENCE_ID})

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
