"""Verify the restore operator's inventory file contract without launching a database."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


PARSER = Path(__file__).resolve().parents[1] / "ops" / "restore-key-inventory.py"
PROJECT = "d" * 24


class InventoryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "approvals.json"

    def parse(self, path=None):
        return subprocess.run([sys.executable, "-I", str(PARSER), str(path or self.path)],
                              capture_output=True, text=True, timeout=3)

    def test_supported_roles(self):
        roles = ["editor", "deploy", "reader", "writer", "scheduler", "role:seller", "operation:checkout",
                 "queue:invoices", "cache:catalog", "function:price"]
        entries = [{"project_id": PROJECT, "id": f"{i:024x}", "role": role} for i, role in enumerate(roles)]
        self.path.write_text(json.dumps({"version": 1, "keys": entries}))
        self.path.chmod(0o600)
        result = self.parse()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["\t".join(item.values()) for item in entries])

    def test_invalid_or_ambiguous_metadata(self):
        good = {"project_id": PROJECT, "id": "a" * 24, "role": "reader"}
        for raw in (
            '{"version":1,"keys":[],"keys":[]}',
            '{"version":true,"keys":[]}',
            json.dumps({"version": 1, "keys": [good, good]}),
            json.dumps({"version": 1, "keys": [good, {**good, "key": "unexpected-secret-field"}]}),
            json.dumps({"version": 1, "keys": [good, {**good, "id": "f" * 24, "role": "role:*"}]}),
            " " * (2**20 + 1),
        ):
            self.path.write_text(raw)
            self.path.chmod(0o600)
            result = self.parse()
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertNotIn("unexpected-secret-field", result.stderr)

    def test_writable_or_symlink_inventory(self):
        self.path.write_text('{"version":1,"keys":[]}')
        self.path.chmod(0o620)
        self.assertNotEqual(self.parse().returncode, 0)
        self.path.chmod(0o600)
        link = self.path.with_suffix(".link")
        link.symlink_to(self.path)
        self.assertNotEqual(self.parse(link).returncode, 0)
        self.assertEqual(self.parse().returncode, 0)


if __name__ == "__main__":
    unittest.main()
