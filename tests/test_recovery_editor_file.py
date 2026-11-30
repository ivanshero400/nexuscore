"""Exercise delivery of recovery credentials on a real local filesystem."""
import errno
import importlib.util
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch


module_spec = importlib.util.spec_from_file_location(
    "recover_editor", Path(__file__).resolve().parents[1] / "ops" / "recover_editor.py")
recover_editor = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(recover_editor)


class EditorDeliveryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.directory = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.directory)
        self.path = self.folder / "editor.json"
        self.receipt = {"role": "editor", "key": "test-fixture"}

    def test_complete_durable_receipt_before_linking(self):
        fsync = os.fsync
        events = []

        def observe(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                self.assertEqual(json.loads(self.path.read_text()), self.receipt)
                events.append("directory")
            else:
                self.assertFalse(self.path.exists())
                self.assertEqual(stat.S_IMODE(os.fstat(fd).st_mode), 0o600)
                events.append("file")
            fsync(fd)

        with patch.object(recover_editor.os, "fsync", side_effect=observe):
            recover_editor.persist(self.directory, self.path.name, self.receipt)
        self.assertEqual(events, ["file", "directory"])
        self.assertEqual(list(self.folder.iterdir()), [self.path])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_partial_write_does_not_publish_filename(self):
        def interrupted(value, target):
            target.write('{"role":')
            target.flush()
            self.assertFalse(self.path.exists())
            raise OSError(errno.ENOSPC, "simulated write failure")

        with patch.object(recover_editor.json, "dump", side_effect=interrupted):
            with self.assertRaises(OSError) as caught:
                recover_editor.persist(self.directory, self.path.name, self.receipt)
        self.assertEqual(caught.exception.errno, errno.ENOSPC)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_file_fsync_failure_does_not_publish_filename(self):
        with patch.object(recover_editor.os, "fsync", side_effect=OSError(errno.ENOSPC, "simulated sync failure")):
            with self.assertRaises(OSError):
                recover_editor.persist(self.directory, self.path.name, self.receipt)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_existing_destination_is_preserved(self):
        self.path.write_bytes(b"existing file")
        with self.assertRaises(FileExistsError):
            recover_editor.persist(self.directory, self.path.name, self.receipt)
        self.assertEqual(self.path.read_bytes(), b"existing file")
        self.assertEqual(list(self.folder.iterdir()), [self.path])


if __name__ == "__main__":
    unittest.main()
