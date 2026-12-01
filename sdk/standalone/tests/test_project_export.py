import copy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import export_project
from test_project_profile import PROJECT, frozen


class ProjectExportTests(unittest.TestCase):
    @patch("export_project.editor_schema")
    def test_plan_and_export_apply_same_runtime_byte_limit(self, read):
        source = frozen()
        read.return_value = source
        _, manifest = export_project.compile_application(source, PROJECT)
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "release"
            with patch.object(export_project, "MAX_MANIFEST_BYTES", len(manifest) - 1):
                plan = export_project.export("http://localhost", PROJECT, "editor")
                self.assertEqual(plan["issues"][0]["code"], "manifest_too_large")
                self.assertFalse(plan["supported"])
                self.assertEqual(plan, export_project.export("http://localhost", PROJECT, "editor", destination))
                self.assertFalse(destination.exists())
            with patch.object(export_project, "MAX_MANIFEST_BYTES", len(manifest)):
                export_project.export("http://localhost", PROJECT, "editor", destination)
                self.assertEqual((destination / "manifest.json").read_bytes(), manifest)

    @patch("export_project.editor_schema")
    def test_changed_definition_cannot_publish(self, read):
        original = frozen()
        successor = copy.deepcopy(original)
        successor["version"] += 1
        read.side_effect = [original, successor]
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(export_project.ExportError, "changed during export"):
                export_project.export("http://localhost", PROJECT, "editor", Path(folder) / "release")
            self.assertEqual(list(Path(folder).iterdir()), [])
