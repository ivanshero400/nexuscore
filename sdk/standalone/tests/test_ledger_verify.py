import hashlib
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import unittest

STANDALONE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(STANDALONE / "laravel_inventory/bin"))
import ledger_verify as ledger

ITEM = "00000000-0000-4000-8000-000000000001"
SALE = "00000000-0000-4000-8000-000000000002"
SCHEMA = (STANDALONE / "laravel_inventory/bin/inventory-schema-v1.sql").read_text()


class LedgerVerifier(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.count = 0

    def release(self, *, opening=((ITEM, "east", 11),), revision=3, digest=None, handoff=None, generation=1,
                scope_names=("east", "west"), schema=SCHEMA, **profile):
        self.count += 1
        directory = self.root / str(self.count)
        directory.mkdir()
        seed = directory / "seed.sqlite"
        dataset = f"{self.count:064x}"
        with closing(sqlite3.connect(seed)) as db, db:
            db.executescript(schema)
            db.execute("INSERT INTO meta VALUES(?)", (dataset,))
            db.executemany("INSERT INTO inventory VALUES(?,?,?)", opening)
        m = {"format": "nexuscore.laravel-inventory.v1", "project_id": "a" * 24,
             "definition_version": revision, "definition_digest": digest or f"{revision:064x}",
             "dataset_id": dataset, "seed_sha256": hashlib.sha256(seed.read_bytes()).hexdigest(),
             "operation": "reserve", "take_step": "take", "insert_step": "record", "item_input": "id",
             "quantity_input": "units", "stock_resource": "items", "stock_field": "available",
             "scopes": list(scope_names), **profile}
        (directory / "manifest.json").write_text(json.dumps(m))
        if handoff is not None:
            capture = {k: m[k] for k in ledger.CAPTURE_BINDINGS}
            capture.update(format="nexuscore.inventory-handoff.v1", generation=generation, fence_id=handoff)
            (directory / "handoff.json").write_text(json.dumps(capture))
        return directory

    def test_cli_requires_explicit_manual_source(self):
        source = self.release(handoff="5" * 32)
        target = self.release(handoff="5" * 32)
        shutil.copytree(STANDALONE / "laravel_inventory/bin", target / "bin")
        live, backup = self.root / "live.sqlite", self.root / "rollback.sqlite"
        shutil.copyfile(source / "seed.sqlite", live)
        live.chmod(0o600)

        def invoke(*options, refusal=None):
            proc = subprocess.run([sys.executable, target / "bin/migrate-inventory.py", "--from-release", source,
                                   "--database", live, "--backup", backup, *options],
                                  capture_output=True, timeout=10)
            if refusal:
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, b"")
                self.assertEqual(json.loads(proc.stderr)["error"]["code"], refusal)
                return
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)["status"]

        before = live.read_bytes()
        (target / "handoff.json").unlink()
        invoke("--allow-manual-source", refusal="invalid_release")
        (source / "handoff.json").unlink()
        invoke("--plan", refusal="manual_source_approval_required")
        invoke(refusal="manual_source_approval_required")
        self.assertEqual(live.read_bytes(), before)
        self.assertFalse(backup.exists())
        self.assertEqual(invoke("--plan", "--allow-manual-source"), "planned")
        self.assertFalse(backup.exists())

        shutil.copyfile(target / "seed.sqlite", backup)
        backup.chmod(0o400)
        invoke("--plan", "--allow-manual-source", refusal="backup_unavailable")
        self.assertEqual(live.read_bytes(), before)
        self.assertEqual(backup.read_bytes(), (target / "seed.sqlite").read_bytes())
        backup.unlink()
        self.assertEqual(invoke("--allow-manual-source"), "migrated")
        self.assertEqual(invoke("--allow-manual-source"), "already_applied")

    def connection(self, release):
        db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(db.close)
        db.deserialize(release.seed.read_bytes())
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @staticmethod
    def buy(db, qty=2):
        db.execute("UPDATE inventory SET units=units-? WHERE id=?", (qty, ITEM))
        db.execute("INSERT INTO reservations VALUES(?,?,?,'checkout','east')", (SALE, ITEM, qty))
        db.execute("INSERT INTO receipts VALUES('checkout','purchase-1','east',?,?,?)", (ITEM, qty, SALE))

    @staticmethod
    def upgrade(db, source, target):
        if db.execute("PRAGMA user_version").fetchone() == (0,):
            db.execute("ALTER TABLE receipts RENAME TO inventory_receipts_v2")
            db.execute(ledger.HISTORY_SQL)
            db.execute("PRAGMA user_version=2")
        db.execute("INSERT INTO inventory_migrations VALUES(NULL,?,?,?,?,?)",
                   (source.manifest["dataset_id"], target.manifest["dataset_id"], ledger.release_sha256(source),
                    ledger.release_sha256(target), "b" * 64))
        db.execute("UPDATE meta SET dataset_id=?", (target.manifest["dataset_id"],))

    def test_exact_stock_principal_and_receipt_survive_format_change(self):
        first = ledger.load_release(self.release())
        second = ledger.load_release(self.release(revision=4))
        third = ledger.load_release(self.release(revision=5))
        db = self.connection(first)
        db.execute("BEGIN IMMEDIATE")
        self.buy(db)
        results = []
        for previous, current in ((None, first), (first, second), (second, third)):
            if previous is not None:
                ledger.check_compatibility(previous, current)
                self.upgrade(db, previous, current)
            result = ledger.verify_ledger(db, current)
            self.assertTrue(db.in_transaction)
            self.assertEqual([result[k] for k in ("items", "scopes", "receipts", "reservations")], [1, 2, 1, 1])
            results.append(result["storage_version"])
        self.assertEqual(results, [1, 2, 2])
        # Validation also accepts SQLite's native planner statistics.
        db.execute("ANALYZE")
        ledger.verify_ledger(db, third)
        db.execute("ROLLBACK")
        self.assertEqual(ledger.verify_ledger(db, first)["receipts"], 0)

    def test_limits_are_per_item_and_inputs_can_use_full_signed_integer_range(self):
        release = ledger.load_release(self.release(opening=((ITEM, "east", ledger.MAX_INT),)))
        db = self.connection(release)
        self.buy(db, ledger.MAX_INT)
        self.assertEqual(ledger.verify_ledger(db, release)["reservations"], 1)
        db.execute("UPDATE inventory SET units=1")
        with self.assertRaisesRegex(ValueError, "minus recorded sales"):
            ledger.verify_ledger(db, release)

    def test_reject_unmatched_sales_scopes_keys_and_stock(self):
        release = ledger.load_release(self.release())
        for query in ("DELETE FROM receipts", "UPDATE receipts SET idempotency_key=''",
                      "UPDATE receipts SET scope='west'", "UPDATE reservations SET principal='INVALID'",
                      "UPDATE inventory SET units=10"):
            with self.subTest(query=query):
                db = self.connection(release)
                self.buy(db)
                db.execute("PRAGMA foreign_keys=OFF")
                db.execute(query)
                with self.assertRaises(ValueError):
                    ledger.verify_ledger(db, release)
                db.close()

    def test_equal_total_with_changed_item_balances_fails(self):
        other = "00000000-0000-4000-8000-000000000003"
        release = ledger.load_release(self.release(opening=((ITEM, "east", 11), (other, "west", 5))))
        db = self.connection(release)
        db.execute("UPDATE inventory SET units=units+CASE scope WHEN 'east' THEN 1 ELSE -1 END")
        with self.assertRaisesRegex(ValueError, "minus recorded sales"):
            ledger.verify_ledger(db, release)

    def test_require_exact_schema_and_reject_unexpected_objects(self):
        release = ledger.load_release(self.release())
        for query in ("CREATE TABLE extra(x)", "CREATE INDEX extra ON inventory(scope)",
                      "CREATE TRIGGER extra AFTER UPDATE ON inventory BEGIN SELECT 1; END;",
                      "PRAGMA user_version=5"):
            with self.subTest(query=query):
                db = self.connection(release)
                db.execute(query)
                with self.assertRaises(ValueError):
                    ledger.verify_ledger(db, release)
                db.close()
        changed = self.release(schema=SCHEMA.replace(", scope) REFERENCES inventory(id, scope)",
                                                    ", scope) REFERENCES inventory(id, scope) ON UPDATE CASCADE"))
        with self.assertRaisesRegex(ValueError, "constraints"):
            ledger.load_release(changed)

    def test_chain_binds_release_and_validates_all_intermediate_steps(self):
        a, b, c = [ledger.load_release(self.release()) for _ in range(3)]
        db = self.connection(a)
        self.upgrade(db, a, b)
        self.upgrade(db, b, c)
        for sql, value in (("UPDATE inventory_migrations SET sequence=7 WHERE sequence=2", None),
                           ("UPDATE inventory_migrations SET source_release_sha256=? WHERE sequence=2", "c" * 64),
                           ("UPDATE inventory_migrations SET target_release_sha256=? WHERE sequence=2", "c" * 64),
                           ("UPDATE inventory_migrations SET target_dataset=? WHERE sequence=2", a.manifest["dataset_id"])):
            with self.subTest(sql=sql):
                db.execute("BEGIN")
                db.execute(sql, () if value is None else (value,))
                with self.assertRaises(ValueError):
                    ledger.verify_ledger(db, c)
                db.execute("ROLLBACK")

    def test_reject_identity_scope_policy_and_projection_changes(self):
        source = ledger.load_release(self.release())
        with self.assertRaisesRegex(ValueError, "distinctly"):
            ledger.check_compatibility(source, source)
        for config in ({"revision": 2}, {"digest": "f" * 64}, {"project_id": "f" * 24}, {"take_step": "other"},
                       {"scope_names": ("east",)}, {"opening": ((ITEM, "east", 12),)},
                       {"opening": ((ITEM, "west", 11),)}, {"opening": ()}):
            with self.subTest(config=config):
                with self.assertRaises(ValueError):
                    ledger.check_compatibility(source, ledger.load_release(self.release(**config)))

    def test_unlinked_guarded_releases_require_one_exact_acquisition(self):
        first = ledger.load_release(self.release(handoff="a" * 32))
        second = ledger.load_release(self.release(handoff="a" * 32))
        ledger.check_compatibility(first, second)
        for config in ({}, {"handoff": "b" * 32}, {"handoff": "a" * 32, "revision": 4}):
            with self.subTest(config=config):
                with self.assertRaises(ValueError):
                    ledger.check_compatibility(first, ledger.load_release(self.release(**config)))
        manual = ledger.load_release(self.release())
        with self.assertRaisesRegex(ValueError, "two handoff receipts"):
            ledger.check_compatibility(manual, first)

    def successor(self, source, target_id, **settings):
        old = source.handoff
        directory = self.release(handoff=target_id, generation=old["generation"] + 1,
                                 revision=old["definition_version"] + 1, **settings)
        path = directory / "handoff.json"
        new = json.loads(path.read_text())
        link = {k: new[k] for k in ("project_id", *ledger.ACQUISITION_FIELDS)}
        link.update({"previous_" + k: old[k] for k in ledger.ACQUISITION_FIELDS})
        link["release_sha256"] = "9" * 64
        new.update(format="nexuscore.inventory-handoff.v2", continuity=link)
        path.write_text(json.dumps(new))
        return ledger.load_release(directory)

    def test_guarded_continuity_chain_preserves_sale_and_binds_exact_source(self):
        first = ledger.load_release(self.release(handoff="a" * 32))
        second = self.successor(first, "b" * 32)
        third = self.successor(second, "c" * 32)
        db = self.connection(first)
        self.buy(db)
        for previous, current in ((first, second), (second, third)):
            ledger.check_compatibility(previous, current)
            self.upgrade(db, previous, current)
            self.assertEqual(ledger.verify_ledger(db, current)["receipts"], 1)
        self.assertEqual(db.execute("SELECT id FROM reservations").fetchall(), [(SALE,)])
        self.assertEqual(db.execute("SELECT units FROM inventory").fetchall(), [(9,)])
        sibling = ledger.load_release(self.release(handoff="d" * 32))
        same_id_other_digest = ledger.load_release(self.release(handoff="a" * 32, digest="f" * 64))
        for previous, current in ((sibling, second), (same_id_other_digest, second), (first, third), (second, first)):
            with self.subTest(previous=previous.manifest["dataset_id"], current=current.manifest["dataset_id"]):
                with self.assertRaises(ValueError):
                    ledger.check_compatibility(previous, current)

        # The historical fingerprint covers the exact exported proof.
        file = third.root / "handoff.json"
        altered = json.loads(file.read_bytes())
        altered["continuity"]["release_sha256"] = "6" * 64
        file.write_text(json.dumps(altered))
        with self.assertRaisesRegex(ValueError, "history"):
            ledger.verify_ledger(db, ledger.load_release(third.root))

    def test_continuity_cannot_change_sellers_or_opening_stock(self):
        source = ledger.load_release(self.release(handoff="a" * 32))
        for config in ({"scope_names": ("east",)}, {"opening": ((ITEM, "west", 11),)},
                       {"opening": ((ITEM, "east", 12),)}, {"item_input": "changed"}):
            with self.subTest(config=config):
                target = self.successor(source, "b" * 32, **config)
                with self.assertRaises(ValueError):
                    ledger.check_compatibility(source, target)

    def test_cli_rejects_sibling_then_preserves_sale_through_guarded_upgrade_and_retry(self):
        source = ledger.load_release(self.release(handoff="a" * 32))
        sibling = ledger.load_release(self.release(handoff="f" * 32))
        target = self.successor(source, "b" * 32)
        wrong_target = self.successor(sibling, "c" * 32)
        live, backup = self.root / "live.sqlite", self.root / "rollback.sqlite"
        shutil.copyfile(source.seed, live)
        live.chmod(0o600)
        with closing(sqlite3.connect(live)) as db, db:
            self.buy(db)
        original = live.read_bytes()

        def invoke(release, *flags):
            program = release.root / "bin/migrate-inventory.py"
            return subprocess.run([sys.executable, program, "--from-release", source.root,
                                   "--database", live, "--backup", backup, *flags], capture_output=True, timeout=10)

        for app in (target, wrong_target):
            shutil.copytree(STANDALONE / "laravel_inventory/bin", app.root / "bin")
        for flags in (("--plan",), (), ("--allow-manual-source",)):
            failed = invoke(wrong_target, *flags)
            self.assertNotEqual(failed.returncode, 0)
            self.assertEqual(json.loads(failed.stderr)["error"]["code"], "invalid_release")
            self.assertEqual(live.read_bytes(), original)
            self.assertFalse(backup.exists())
        for flags, status in ((("--plan",), "planned"), ((), "migrated"), ((), "already_applied")):
            completed = invoke(target, *flags)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            result = json.loads(completed.stdout)
            self.assertEqual((result["status"], result["reservations"], result["receipts"]), (status, 1, 1))
        for path, release in ((live, target), (backup, source)):
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                self.assertEqual(ledger.verify_ledger(db, release)["receipts"], 1)
                self.assertEqual(db.execute("SELECT id FROM reservations").fetchone(), (SALE,))

    def test_same_hold_recapture_accepts_both_receipt_formats_and_consistent_history(self):
        first = ledger.load_release(self.release(handoff="a" * 32))
        second = self.successor(first, "b" * 32)
        same_hold = ledger.load_release(self.release(revision=4, handoff="b" * 32, generation=2))
        ledger.check_compatibility(second, same_hold)
        ledger.check_compatibility(same_hold, second)
        recapture = self.successor(first, "b" * 32)
        ledger.check_compatibility(second, recapture)
        path = recapture.root / "handoff.json"
        obj = json.loads(path.read_bytes())
        obj["continuity"]["previous_fence_id"] = "e" * 32
        path.write_text(json.dumps(obj))
        with self.assertRaisesRegex(ValueError, "Conflicting history"):
            ledger.check_compatibility(second, ledger.load_release(recapture.root))

    def test_continuity_format_target_binding_and_order_are_strict(self):
        source = ledger.load_release(self.release(handoff="a" * 32))
        target = self.successor(source, "b" * 32)
        capture = target.handoff
        link = capture["continuity"]
        bad_links = [
            {**link, "project_id": "8" * 24}, {**link, "definition_version": float(link["definition_version"])},
            {**link, "generation": 2.0}, {**link, "previous_generation": True},
            {**link, "previous_generation": 0}, {**link, "previous_fence_id": link["fence_id"]},
            {**link, "previous_definition_version": 8}, {**link, "definition_digest": "1" * 64},
            {**link, "previous_definition_digest": link["definition_digest"]}, {**link, "release_sha256": "00"},
            {**link, "fence_id": "e" * 32}, {**link, "release_sha256": "F" * 64},
            {**link, "extra": 0}, {k: v for k, v in link.items() if k != "previous_fence_id"},
            None, [], {},
        ]
        cases = [{**capture, "continuity": value} for value in bad_links]
        cases += [{**capture, "format": "nexuscore.inventory-handoff.v1"}, {**capture, "generation": True},
                  {**capture, "generation": 1 << 63}, {k: v for k, v in capture.items() if k != "continuity"}]
        cases.append({**capture, "definition_version": 1 << 31, "continuity": {
            **link, "definition_version": 1 << 31, "previous_definition_version": (1 << 31) - 1,
        }})
        for index, case in enumerate(cases):
            with self.subTest(index=index), self.assertRaises(ValueError):
                ledger.validate_handoff(case)

    def test_release_files_are_bound_and_unambiguous(self):
        root = self.release(handoff="a" * 32)
        tomb = root / "handoff.json"
        h = json.loads(tomb.read_text())
        tomb.write_text(json.dumps({**h, "dataset_id": "f" * 64}))
        with self.assertRaisesRegex(ValueError, "match its release"):
            ledger.load_release(root)
        tomb.write_text(json.dumps({**h, "definition_version": True}))
        with self.assertRaisesRegex(ValueError, "match its release"):
            ledger.load_release(root)
        tomb.unlink()
        manifest = root / "manifest.json"
        original = manifest.read_text()
        manifest.write_text(original.replace('{"format":', '{"format":"ignored","format":'))
        with self.assertRaisesRegex(ValueError, "Repeated JSON"):
            ledger.load_release(root)
        manifest.write_text(original)
        with (root / "seed.sqlite").open("ab") as f:
            f.write(b"x")
        with self.assertRaisesRegex(ValueError, "checksum"):
            ledger.load_release(root)

    def test_ledger_at_old_revision_rejects_forged_identity_without_binding(self):
        a = ledger.load_release(self.release())
        b = ledger.load_release(self.release())
        db = self.connection(a)
        with self.assertRaisesRegex(ValueError, "different dataset"):
            ledger.verify_ledger(db, b)
        self.upgrade(db, a, b)
        db.execute("DELETE FROM inventory_migrations")
        with self.assertRaisesRegex(ValueError, "history"):
            ledger.verify_ledger(db, b)


if __name__ == "__main__":
    unittest.main()
