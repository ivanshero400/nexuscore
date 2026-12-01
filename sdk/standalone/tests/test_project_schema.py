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
    def test_required_reference_and_parent_restrictions(self):
        m = manifest()
        resources = m["profile"]["resources"]
        resources["shops"] = {"fields": {}}
        resources["books"]["fields"]["owner"] = {"type": "uuid", "required": True, "references": "shops"}
        parent_id = "12345678-1234-4321-abcd-111111111111"
        other_id = "23456789-1234-4321-abcd-222222222222"
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(render_schema(m))
            db.execute("INSERT INTO r_shops(id) VALUES(?)", (parent_id,))
            create = "INSERT INTO r_books(id,shop,quantity,owner) VALUES(?, 'store', 1, ?)"
            for invalid in (None, other_id, parent_id.upper(), parent_id + "\0", "", parent_id.encode()):
                with self.subTest(value=invalid), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(create, (ITEM, invalid))
            db.execute(create, (ITEM, parent_id))
            self.assertEqual(db.execute("SELECT owner FROM r_books WHERE owner=?", (parent_id.upper(),)).fetchone(), (parent_id,))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM r_shops WHERE id=?", (parent_id,))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE r_shops SET id=? WHERE id=?", (other_id, parent_id))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE r_books SET owner=? WHERE id=?", (other_id, ITEM))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            paths = list(db.execute("EXPLAIN QUERY PLAN SELECT id FROM r_books WHERE owner=?", (parent_id,)))
            self.assertTrue(any("INDEX" in row[-1] and "owner" in row[-1] for row in paths))
            db.execute("DELETE FROM r_books")
            db.execute("DELETE FROM r_shops")

    def test_optional_forward_cycle_and_self_reference(self):
        m = manifest()
        resources = m["profile"]["resources"] = {
            "author": {"fields": {}}, "reward": {"fields": {}}}
        resources["author"]["fields"]["reward"] = {"type": "uuid", "required": False, "references": "reward"}
        resources["reward"]["fields"]["author_id"] = {"type": "uuid", "required": True, "references": "author"}
        resources["reward"]["fields"]["next_id"] = {"type": "uuid", "required": False, "references": "reward"}
        reward = "00000000-0000-4000-9000-000000000001"
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(render_schema(m))
            db.execute("INSERT INTO r_author(id) VALUES(?)", (ITEM,))
            db.execute("INSERT INTO r_reward(id, author_id, next_id) VALUES(?, ?, ?)", (reward, ITEM, reward))
            db.execute("UPDATE r_author SET reward=? WHERE id=?", (reward, ITEM))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM r_reward")
            db.execute("UPDATE r_author SET reward=NULL")
            db.execute("DELETE FROM r_reward")
            db.execute("DELETE FROM r_author")
            self.assertEqual(list(db.execute("PRAGMA foreign_key_check")), [])

    def test_reference_requires_valid_compiled_target(self):
        m = manifest()
        for kind, target in (("uuid", None), ("uuid", "unknown"), ("uuid", "bad name"), ("text", "books")):
            with self.subTest(kind=kind, target=target):
                m["profile"]["resources"]["books"]["fields"]["ref"] = {
                    "type": kind, "required": False, "references": target}
                with self.assertRaises(ValueError):
                    render_schema(m)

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

    def test_independent_installations_get_distinct_persistent_cursor_keys(self):
        second = self.state / "second.sqlite"
        keys = []
        for path in (self.db, second):
            self.assertEqual(self.run_init(path).returncode, 0)
            with closing(sqlite3.connect(path)) as db:
                key, = db.execute("SELECT key FROM nexus_query_cursor WHERE singleton=1").fetchone()
                self.assertIsInstance(key, bytes)
                self.assertEqual(len(key), 32)
                keys.append(key)
            with closing(sqlite3.connect(path)) as reopened:
                self.assertEqual(reopened.execute("SELECT key FROM nexus_query_cursor").fetchall(), [(key,)])
            for public in (self.migration, self.manifest_file):
                self.assertNotIn(key.hex().encode(), public.read_bytes())
        self.assertNotEqual(*keys)

    def test_cursor_reopens_only_on_its_original_installation(self):
        second = self.state / "second.sqlite"
        for path in (self.db, second):
            self.assertEqual(self.run_init(path).returncode, 0)
        script = r"""
            require $argv[1].'/project.php';
            require_once $argv[1].'/query_cursor.php';
            $db = new PDO('sqlite:'.$argv[2]);
            $key = project_cursor_key($db);
            $query = (object)['resource' => 'books', 'fields' => ['id']];
            $signature = project_cursor_binding(hash_file('sha256', $argv[3]), 'test role digest', 'east', $query);
            $cursor = stream_get_contents(STDIN);
            try {
                echo $cursor === '' ? project_seal_cursor($key, $signature, $argv[4])
                                    : project_open_cursor($key, $signature, $cursor);
            } catch (ProjectRequestError $error) {
                echo $error->kind;
            }
        """

        def invoke(path, cursor=''):
            cmd = [self.php, "-r", script, str(STANDALONE / "laravel_project"), str(path), str(self.manifest_file), ITEM]
            return subprocess.run(cmd, input=cursor, capture_output=True, text=True, timeout=10, check=True).stdout

        cursor = invoke(self.db)
        self.assertEqual(len(cursor), 96)
        self.assertEqual(invoke(self.db, cursor), ITEM)
        self.assertEqual(invoke(second, cursor), 'invalid_cursor')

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
