import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest


TEMPLATES = Path(__file__).resolve().parents[1] / "laravel_project"
# Use the actual PHP functions and exception types. Fix the clock only in this local test.
RUNTIME = r"""
require $argv[1].'/project.php';
require_once $argv[1].'/query_cursor.php';
$case = json_decode(stream_get_contents(STDIN), false, 32, JSON_THROW_ON_ERROR);
$key = str_repeat('k', 32);
$initial = project_cursor_binding('manifest', 'token digest', 'east', $case->query);
$cursor = project_seal_cursor($key, $initial, $case->anchor, 10000);
$bound = project_cursor_binding($case->manifest, $case->digest, $case->role, $case->resume);
if ($case->modify === 'tag') {
    $cursor[95] = $cursor[95] === 'A' ? 'B' : 'A';
} elseif ($case->modify === 'padded') {
    $cursor .= '=';
} elseif ($case->modify === 'key') {
    $key = str_repeat('z', 32);
}
try {
    $anchor = project_open_cursor($key, $bound, $cursor, $case->now);
    $different = project_seal_cursor($key, $bound, $anchor, 10000);
    echo json_encode(['anchor' => $anchor, 'different_seal' => $different !== $cursor]);
} catch (ProjectRequestError $error) {
    echo json_encode(['status' => $error->status, 'code' => $error->kind]);
}
"""


class ProjectCursorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.php = os.getenv("NEXUS_TEST_PHP") or shutil.which("php")
        if not cls.php or subprocess.run([cls.php, "-r", "exit(extension_loaded('openssl') ? 0 : 1);"],
                                         capture_output=True).returncode:
            raise unittest.SkipTest("Set NEXUS_TEST_PHP to PHP with OpenSSL")

    def check_cursor(self, **changes):
        query = {"resource": "books", "fields": ["title", "price"],
                 "include": [{"via": "publisher", "fields": ["name"]}]}
        resume = {"include": [{"fields": ["name"], "via": "publisher"}], "fields": query["fields"],
                  "resource": "books", "limit": 25, "cursor": "removed from binding"}
        anchor = "01234567-1234-4abc-8def-000000000001"
        case = {"query": query, "anchor": anchor, "manifest": "manifest", "digest": "token digest",
                "role": "east", "resume": resume, "now": 10899, "modify": "", **changes}
        proc = subprocess.run([self.php, "-r", RUNTIME, str(TEMPLATES)], check=True, timeout=10,
                              input=json.dumps(case), capture_output=True, text=True)
        return json.loads(proc.stdout)

    def test_reordered_query_and_default_limit_resume_before_expiry(self):
        good = self.check_cursor()
        self.assertEqual(good, {"anchor": "01234567-1234-4abc-8def-000000000001", "different_seal": True})

    def test_context_expiry_and_wire_refusals(self):
        for change in ({"role": "west"}, {"digest": "rotated"}, {"manifest": "new revision"},
                       {"now": 10900}, {"modify": "key"}, {"modify": "tag"}, {"modify": "padded"},
                       {"resume": {"resource": "books", "fields": ["price", "title"]}}):
            with self.subTest(change=change):
                self.assertEqual(self.check_cursor(**change), {"status": 400, "code": "invalid_cursor"})
