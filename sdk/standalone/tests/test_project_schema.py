from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

STANDALONE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(STANDALONE))
from project_schema import render_schema


def manifest():
    types = {"shop": ("text", True), "quantity": ("integer", True), "listed": ("boolean", False)}
    fields = {k: {"type": kind, "required": required, "private": False} for k, (kind, required) in types.items()}
    return {"format": "nexuscore.laravel-project.v1", "project_id": "a" * 24, "definition_version": 3,
            "definition_digest": "b" * 64, "profile": {"resources": {"books": {"fields": fields}}}}


ITEM = "abcdef12-3456-4abc-8def-1234567890ab"


class SchemaTests(unittest.TestCase):
    def test_typed_rows_and_identifiers(self):
        m = manifest()
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(render_schema(m))
            insert = "INSERT INTO r_books(id,shop,quantity,listed) VALUES(?,?,?,?)"
            for args in [(ITEM.upper(), "A", 1, 0), (ITEM + "\0", "A", 1, 0), (ITEM, None, 1, 0),
                         (ITEM, "A\0B", 1, 0), (ITEM, "A", 1.5, 0), (ITEM, "A", 1, 2)]:
                with self.subTest(args=args), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(insert, args)
            db.execute(insert, (ITEM, "east", 9223372036854775807, None))
            self.assertEqual(db.execute("SELECT id,quantity,listed FROM r_books WHERE id=?", (ITEM.upper(),)).fetchone(),
                             (ITEM, 9223372036854775807, None))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(insert, (ITEM, "east", 1, 1))

    def test_reproducible_migration(self):
        m = manifest()
        original = render_schema(m)
        r = m["profile"]["resources"]["books"]
        r["fields"] = dict(reversed(list(r["fields"].items())))
        self.assertEqual(render_schema(m), original)


class InitializerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.php = os.getenv("NEXUS_TEST_PHP") or shutil.which("php")
        if not cls.php or subprocess.run([cls.php, "-r", 'exit(extension_loaded("pdo_sqlite") ? 0 : 1);'],
                                         capture_output=True).returncode:
            raise unittest.SkipTest("Set NEXUS_TEST_PHP to PHP with PDO SQLite")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.release = self.root / "release"
        (self.release / "bin").mkdir(parents=True)
        ddl = self.release / "database/migrations"
        ddl.mkdir(parents=True)
        self.command = self.release / "bin/init-project.php"
        shutil.copyfile(STANDALONE / "laravel_project/bin/init-project.php", self.command)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.db = self.state / "live.sqlite"
        self.manifest = manifest()
        self.migration = ddl / "001_initial.sql"
        self.migration.write_text(render_schema(self.manifest))
        self.manifest["migration_sha256"] = hashlib.sha256(self.migration.read_bytes()).hexdigest()
        self.manifest_file = self.release / "manifest.json"
        self.manifest_file.write_text(json.dumps(self.manifest))

    def run_init(self, path=None):
        return subprocess.run([self.php, self.command], env={**os.environ, "NEXUS_PROJECT_DB": str(path or self.db)},
                              capture_output=True, timeout=10)

    def test_concurrent_init_and_redeployment(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = [r.returncode for r in pool.map(lambda _: self.run_init(), range(8))]
        self.assertEqual(statuses.count(0), 1)
        identity = self.db.stat()
        self.assertEqual(identity.st_mode & 0o777, 0o600)
        self.assertEqual(identity.st_nlink, 1)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT project_id,definition_version,definition_digest,manifest_sha256 FROM nexus_project").fetchone(),
                             ("a" * 24, 3, "b" * 64, hashlib.sha256(self.manifest_file.read_bytes()).hexdigest()))
            db.execute("INSERT INTO r_books(id,shop,quantity) VALUES(?,?,?)", (ITEM, "east", 3))
            db.commit()
        before = self.db.read_bytes()
        self.assertNotEqual(self.run_init().returncode, 0)
        self.manifest["definition_version"] = 4
        self.manifest_file.write_text(json.dumps(self.manifest))
        self.assertNotEqual(self.run_init().returncode, 0)
        self.assertEqual(self.db.stat().st_ino, identity.st_ino)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(list(self.state.iterdir()), [self.db])

    def test_refuses_untrusted_migration_and_paths(self):
        self.state.chmod(0o755)
        self.assertNotEqual(self.run_init().returncode, 0)
        self.state.chmod(0o700)
        alias = self.root / "alias"
        alias.symlink_to(self.state)
        for path in [alias / "live", self.release / "live", self.state / ".project-init-other", self.db.with_suffix(".sqlite-wal")]:
            self.assertNotEqual(self.run_init(path).returncode, 0)
        self.migration.write_text(self.migration.read_text() + "\n")
        self.assertNotEqual(self.run_init().returncode, 0)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_completes_only_its_own_interrupted_publication(self):
        self.assertEqual(self.run_init().returncode, 0)
        fp = hashlib.sha256(self.manifest_file.read_bytes()).hexdigest()
        prefix = hashlib.sha256(f"{self.db}|{fp}".encode()).hexdigest()
        unrelated = self.state / "other.sqlite"
        os.link(self.db, unrelated)
        self.assertNotEqual(self.run_init().returncode, 0)
        hidden = self.state / (".project-init-" + prefix + "-" + "e" * 32)
        unrelated.rename(hidden)
        inode = self.db.stat().st_ino
        self.assertEqual(self.run_init().returncode, 0)
        self.assertEqual(self.db.stat().st_ino, inode)
        self.assertEqual(self.db.stat().st_nlink, 1)
        self.assertEqual(list(self.state.iterdir()), [self.db])
