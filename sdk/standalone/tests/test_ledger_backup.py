"""Exercise SQLite rollback publication independently of the migration's schema changes."""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / "laravel_inventory" / "bin"
sys.path.insert(0, str(BIN))
import ledger_backup as ops


class RollbackSnapshotTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.release = self.root / "release"
        self.release.mkdir(mode=0o700)
        self.database = self.root / "stock.sqlite"
        self.backup = self.root / "rollback.sqlite"
        self.database.touch(mode=0o600)
        with closing(sqlite3.connect(self.database, isolation_level=None)) as db:
            db.execute("CREATE TABLE stock (item TEXT PRIMARY KEY, quantity INTEGER NOT NULL)")
            db.execute("INSERT INTO stock VALUES ('manual',17)")

    def snapshot(self):
        return ops.snapshot(self.database, self.backup, (self.release,), self.database.lstat())

    def test_wal_and_delete_copy_committed_rows_and_permissions(self):
        for mode in ("wal", "delete"):
            with self.subTest(mode=mode), closing(sqlite3.connect(self.database, isolation_level=None)) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode="+mode).fetchone(), (mode,))
                db.execute("UPDATE stock SET quantity=quantity-1")
                db.execute("BEGIN IMMEDIATE")
                quantity = db.execute("SELECT quantity FROM stock").fetchone()
                digest = self.snapshot()
                ops.verify_published_backup(self.backup, digest)
                self.assertEqual(self.backup.stat().st_mode & 0o777, 0o400)
                inode = self.backup.stat().st_ino
                with closing(sqlite3.connect(self.backup.as_uri()+"?mode=ro&immutable=1", uri=True)) as rollback:
                    self.assertEqual(rollback.execute("SELECT quantity FROM stock").fetchone(), quantity)
                    self.assertEqual(rollback.execute("PRAGMA journal_mode").fetchone(), ("delete",))
                self.assertEqual(self.snapshot(), digest)
                self.assertEqual(self.backup.stat().st_ino, inode)
                self.backup.unlink()

    def test_precommit_retry_refuses_newer_source_and_keeps_old_rollback(self):
        with closing(sqlite3.connect(self.database, isolation_level=None)) as live:
            live.execute("BEGIN IMMEDIATE")
            original = self.snapshot()
            live.execute("COMMIT")
            live.execute("UPDATE stock SET quantity=quantity-2")
            live.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(ValueError, "different data"):
                self.snapshot()
            ops.verify_published_backup(self.backup, original)
            with self.assertRaisesRegex(ValueError, "differs"):
                ops.verify_published_backup(self.backup, "0" * 64)
            self.assertEqual(live.execute("SELECT quantity FROM stock").fetchone(), (15,))

    def test_plan_compares_existing_backup_without_writing(self):
        with closing(sqlite3.connect(self.database, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            ops.check_existing_backup(db, self.backup)
            self.assertFalse(self.backup.exists())
            digest = self.snapshot()
            before = self.backup.stat()
            ops.check_existing_backup(db, self.backup)
            db.execute("UPDATE stock SET quantity=quantity-1")
            with self.assertRaisesRegex(ValueError, "different data"):
                ops.check_existing_backup(db, self.backup)
            self.assertEqual(self.backup.stat().st_mtime_ns, before.st_mtime_ns)
            ops.verify_published_backup(self.backup, digest)

    def test_repaged_but_equivalent_rollback_can_be_reused(self):
        with closing(sqlite3.connect(self.database, isolation_level=None)) as live:
            live.execute("BEGIN IMMEDIATE")
            first = self.snapshot()
            self.backup.chmod(0o600)
            with closing(sqlite3.connect(self.backup, isolation_level=None)) as stored:
                stored.execute("PRAGMA page_size=8192")
                stored.execute("VACUUM")
            self.backup.chmod(0o400)
            repacked = hashlib.sha256(self.backup.read_bytes()).hexdigest()
            self.assertNotEqual(repacked, first)
            inode = self.backup.stat().st_ino
            self.assertEqual(self.snapshot(), repacked)
            self.assertEqual(self.backup.stat().st_ino, inode)

    def test_paths_reject_aliases_and_sidecar_collisions(self):
        self.backup.symlink_to(self.database)
        with self.assertRaises(ValueError):
            self.snapshot()
        self.backup.unlink()
        os.link(self.database, self.backup)
        with self.assertRaises(ValueError):
            self.snapshot()
        self.backup.unlink()
        for path in (self.database, self.database.with_suffix(".sqlite-wal"), self.release / "evidence.sqlite"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                ops.validate_paths(self.database, path, (self.release,))
        sidecar = Path(str(self.backup)+"-journal")
        sidecar.write_text("leave this file untouched")
        with self.assertRaises(ValueError):
            self.snapshot()
        self.assertFalse(self.backup.exists())
        self.assertEqual(sidecar.read_text(), "leave this file untouched")

    def test_path_identity_remains_pinned(self):
        previous = self.database.lstat()
        alternate = self.database.with_suffix(".copy")
        alternate.write_bytes(self.database.read_bytes())
        alternate.chmod(0o600)
        alternate.replace(self.database)
        with self.assertRaisesRegex(ValueError, "path changed"):
            ops.snapshot(self.database, self.backup, (self.release,), previous)
        self.assertFalse(self.backup.exists())

    def test_concurrent_unrelated_publication_is_preserved(self):
        publish = ops._publish
        def race(fd, temp, dest):
            self.backup.write_bytes(b"unrelated operator file")
            self.backup.chmod(0o400)
            publish(fd, temp, dest)
        with closing(sqlite3.connect(self.database, isolation_level=None)) as live, patch.object(ops, "_publish", race):
            live.execute("BEGIN IMMEDIATE")
            with self.assertRaises((ValueError, sqlite3.Error)):
                self.snapshot()
        self.assertEqual(self.backup.read_bytes(), b"unrelated operator file")
        self.assertFalse(list(self.root.glob(ops.STAGING+"*")))

    def test_process_loss_before_and_after_publication(self):
        script = """
import os, signal, sqlite3, sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import ledger_backup as ops
live, backup, release = map(Path,sys.argv[2:5])
original = ops._publish
def interrupt(*args):
    if sys.argv[5] == 'after':
        original(*args)
    os.kill(os.getpid(), signal.SIGKILL)
ops._publish = interrupt
db = sqlite3.connect(live, isolation_level=None)
db.execute('BEGIN IMMEDIATE')
ops.snapshot(live,backup,(release,),live.lstat())
"""
        for when in ("before", "after"):
            with self.subTest(when=when):
                result = subprocess.run([sys.executable, "-B", "-c", script, BIN, self.database,
                                         self.backup, self.release, when], timeout=5)
                self.assertEqual(result.returncode, -signal.SIGKILL)
                self.assertEqual(self.backup.exists(), when == "after")
                prior = self.backup.stat() if self.backup.exists() else None
                with closing(sqlite3.connect(self.database, isolation_level=None)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    digest = self.snapshot()
                ops.verify_published_backup(self.backup, digest)
                if prior is not None:
                    self.assertTrue(os.path.samestat(self.backup.stat(), prior))
                self.backup.unlink()


if __name__ == "__main__":
    unittest.main()
