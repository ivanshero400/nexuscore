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

    def test_handoff_file_and_fleet(self):
        receipt = {"format": "nexuscore.inventory-handoff.v1", "project_id": PROJECT,
                   "definition_digest": "a" * 64, "definition_version": 1, "generation": 3,
                   "seed_sha256": "b" * 64, "dataset_id": "c" * 64, "fence_id": "d" * 32}
        def parse(document):
            self.path.write_text(json.dumps(document))
            return subprocess.run([sys.executable, "-I", PARSER, "--handoffs", self.path],
                                  capture_output=True, text=True, timeout=3)
        result = parse(receipt)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.split(), [PROJECT, "3", "1", "a" * 64, "d" * 32])
        self.assertEqual(len(parse([receipt, {**receipt, "project_id": "f" * 24}]).stdout.splitlines()), 2)
        for invalid in ([], [receipt, receipt], {**receipt, "generation": True}, {**receipt, "fence_id": ""},
                        {**receipt, "definition_version": 1 << 31}, {**receipt, "seed_sha256": "invalid"},
                        {**receipt, "generation": 1 << 63}, {**receipt, "extra": 1}):
            result = parse(invalid)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")

    def test_writable_or_symlink_inventory(self):
        self.path.write_text('{"version":1,"keys":[]}')
        self.path.chmod(0o620)
        self.assertNotEqual(self.parse().returncode, 0)
        self.path.chmod(0o600)
        link = self.path.with_suffix(".link")
        link.symlink_to(self.path)
        self.assertNotEqual(self.parse(link).returncode, 0)
        self.assertEqual(self.parse().returncode, 0)

    def test_guarded_handoff_predecessor(self):
        binding = {"project_id": PROJECT, "generation": 3, "definition_version": 2,
                   "definition_digest": "a" * 64, "fence_id": "c" * 32}
        lineage = {**binding, "previous_generation": 2, "previous_definition_version": 1,
                   "previous_fence_id": "d" * 32, "previous_definition_digest": "e" * 64,
                   "release_sha256": "f" * 64}
        receipt = {**binding, "format": "nexuscore.inventory-handoff.v2", "dataset_id": "b" * 64,
                   "seed_sha256": "7" * 64, "continuity": lineage}
        def read(proof):
            self.path.write_text(json.dumps(proof))
            return subprocess.run([sys.executable, "-I", PARSER, "--handoffs", self.path],
                                  capture_output=True, text=True, timeout=3)
        self.assertEqual(read(receipt).stdout.split(), [PROJECT, "3", "2", binding["definition_digest"],
                         binding["fence_id"], "2", "1", "e" * 64, "d" * 32, "f" * 64])
        for changes in ({"generation": 3.0}, {"previous_generation": 1}, {"previous_definition_version": True},
                        {"previous_fence_id": binding["fence_id"]}, {"previous_definition_digest": "a" * 64},
                        {"project_id": "a" * 24}, {"release_sha256": []}, {"extra": "*"}):
            result = read({**receipt, "continuity": {**lineage, **changes}})
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
        for bad in ({k: v for k, v in receipt.items() if k != "continuity"},
                    {**receipt, "format": "nexuscore.inventory-handoff.v1"}):
            self.assertNotEqual(read(bad).returncode, 0)


if __name__ == "__main__":
    unittest.main()
