"""Check the operator input boundary for recovering a verified email binding."""

import hashlib
import importlib.util
import io
from pathlib import Path
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "confirm_email", Path(__file__).resolve().parents[1] / "ops" / "confirm-recovery-email.py")
confirm_email = importlib.util.module_from_spec(spec)
spec.loader.exec_module(confirm_email)


class ConfirmRecoveryEmailTest(unittest.TestCase):
    project = "nexus-restore-" + "1" * 24
    project_id = "2" * 24
    user = "80be44e8-24e1-4018-b4f9-4564489e9e41"

    def test_canonical_input_and_optional_line_ending(self):
        address = b"reader+signed@example.test"
        for ending in (b"", b"\n", b"\r\n"):
            self.assertEqual(confirm_email.read_email_digest(io.BytesIO(address + ending)),
                             hashlib.sha256(address).hexdigest())
        # The stored canonical binding is authoritative for address grammar.
        # The operator accepts printable mailbox syntax, including an internal
        # at-sign, for exact digest comparison with PostgreSQL.
        nested_at = b'"local@tag"@example.test'
        self.assertEqual(confirm_email.read_email_digest(io.BytesIO(nested_at)), hashlib.sha256(nested_at).hexdigest())
        longest = b"x@" + b"a" * 252
        self.assertEqual(confirm_email.read_email_digest(io.BytesIO(longest + b"\r\n")),
                         hashlib.sha256(longest).hexdigest())

    def test_ambiguous_addresses(self):
        for data in (b"", b"a@", b"@z", b"user-without-domain", b"x\rt@example.test", b"x\0@example.test",
                     b"x@example.test\nsecond", b"x@example.test\n\n", b" X@example.test ",
                     b"X@example.test", b"x@" + b"a" * 253, b"x@\xc3\xa9"):
            with self.assertRaises(confirm_email.RecoveryError):
                confirm_email.read_email_digest(io.BytesIO(data))

    def test_invalid_target_never_calls_docker(self):
        with patch.object(confirm_email, "database_command") as command:
            for project, project_id, uuid in (
                    ("nexuscore", self.project_id, self.user),
                    (self.project, "not-an-id", self.user),
                    (self.project, self.project_id, "not-a-uuid")):
                with self.assertRaises(confirm_email.RecoveryError):
                    confirm_email.confirm(project, project_id, uuid, io.BytesIO(b"x@example.test"))
            command.assert_not_called()

    def test_only_digest_reaches_the_database(self):
        # An apostrophe can be part of a legitimate email local part.
        address = "reader's-copy@example.test"
        with patch.object(confirm_email, "database_command", return_value=["private-psql"]), \
             patch.object(confirm_email, "output", return_value="confirmed") as invoke:
            message = confirm_email.confirm(self.project, self.project_id, self.user, io.BytesIO(address.encode()))
            argv, sql = invoke.call_args.args
            self.assertEqual(argv, ["private-psql"])
            self.assertNotIn(address, sql)
            self.assertNotIn(address, message)
            self.assertIn(hashlib.sha256(address.encode()).hexdigest(), sql)


if __name__ == "__main__":
    unittest.main()
