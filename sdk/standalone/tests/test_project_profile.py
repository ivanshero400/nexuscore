import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from project_profile import ExportError, compile_profile, preflight


PROJECT = "f" * 24


def frozen():
    return {"id": PROJECT, "mode": "production", "version": 7, "digest": "c"*64, "spec": {
        "resources": [
            {"name": "books", "fields": [
                {"name": "title", "type": "string", "required": True}, {"name": "seller", "type": "text", "private": True},
                {"name": "copies", "type": "bigint"}, {"name": "published", "type": "bool"}]},
            {"name": "notices", "fields": [{"name": "title", "type": "text"}]},
        ],
        "policies": {"east": {"books": {"methods": ["GET", "POST", "PATCH", "DELETE"], "fields": ["title", "copies"],
                                        "match": {"seller": "شرق", "copies": 0, "published": False}}},
                     "visitors": {"notices": {"methods": ["GET"], "fields": []}}},
    }}


class ProjectProfileTests(unittest.TestCase):
    def test_supported_schema_covers_all_roles_and_preserves_fixed_predicates(self):
        source = frozen()
        original = copy.deepcopy(source)
        report = preflight(source, PROJECT)
        self.assertTrue(report["supported"], report)
        self.assertEqual(report["counts"], {"resources": 2, "fields": 5, "references": 0, "policies": 2, "grants": 2,
                         "functions": 0, "workflows": 0, "schedules": 0, "triggers": 0, "integrations": 0})
        profile = compile_profile(source, PROJECT)
        self.assertEqual(profile["resources"]["books"]["fields"]["copies"],
                         {"type": "integer", "required": False, "private": False})
        self.assertEqual(profile["policies"], {**source["spec"]["policies"], "visitors": {
            "notices": {"methods": ["GET"], "fields": [], "match": {}}}})
        self.assertEqual(original, source)

    def refused(self, source, path):
        report = preflight(source, PROJECT)
        self.assertFalse(report["supported"])
        self.assertIn(path, [entry["path"] for entry in report["issues"]])
        with self.assertRaises(ExportError):
            compile_profile(source, PROJECT)
        return report

    def test_named_requirements_reported_without_exposing_module_bodies(self):
        source = frozen()
        for key in ("functions", "workflows", "triggers", "schedules", "integrations"):
            source["spec"][key] = {"business/~task": {"credential": "DO_NOT_RETURN"}}
        source["spec"]["feature"] = {}
        source["spec"]["session_access"] = "assigned_role"
        report = self.refused(source, "/spec/session_access")
        issues = [entry["path"] for entry in report["issues"]]
        self.assertEqual(len(issues), 7)
        self.assertEqual(sorted(issues), issues)
        self.assertNotIn("DO_NOT_RETURN", str(report))
        for key in ("functions", "workflows", "triggers", "schedules", "integrations"):
            self.assertIn(f"/spec/{key}/business~1~0task", issues)
            self.assertEqual(report["counts"][key], 1)
        self.assertEqual(report, preflight(copy.deepcopy(source), PROJECT))

    def test_schema_and_nested_coverage_fail_closed(self):
        def set_at(source, path, value):
            for part in path[:-1]:
                source = source[part]
            source[path[-1]] = value
        for base, changes in [
            ((), {"mode": "development", "version": True, "id": "1"*24, "digest": None, "extra": None}),
            (("spec", "resources", 0), {"name": "Books", "id": "stable", "indexes": [], "realtime": True, "owner_field": "owner"}),
            (("spec", "resources", 0, "fields", 0), {"name": "id", "required": 1, "private": None, "unique": True,
                                                     "indexed": True, "references": "notices", "type": {"type": "text"}}),
            (("spec", "policies", "east", "books"), {"condition": "other rule", "match": None}),
        ]:
            for key, value in changes.items():
                path = (*base, key)
                with self.subTest(path=path):
                    source = frozen()
                    set_at(source, path, value)
                    self.refused(source, "/" + "/".join(map(str, path)))

    def test_grant_never_drops_or_widens_predicate(self):
        for n, value in [("copies", False), ("copies", "4"), ("copies", 1 << 63), ("published", 1),
                         ("seller", None), ("seller", "north\x00"), ("seller", "\ud800"), ("unknown", "x")]:
            with self.subTest(n=n, value=value):
                source = frozen()
                source["spec"]["policies"]["east"]["books"]["match"][n] = value
                self.refused(source, "/spec/policies/east/books/match/" + n)
        for key, values in (("methods", ["GET", "PUT"]), ("methods", ["GET", "GET"]),
                            ("fields", ["title", "seller"]), ("fields", ["title", "id"]),
                            ("fields", ["title", []]), ("fields", ["title", "title"])):
            with self.subTest(key=key, values=values):
                source = frozen()
                source["spec"]["policies"]["east"]["books"][key] = values
                self.refused(source, f"/spec/policies/east/books/{key}/1")

    def test_conflicting_identifiers_or_unsupported_attributes(self):
        source = frozen()
        source["spec"]["resources"][1]["name"] = "books"
        source["spec"]["resources"][0]["fields"].extend([
            {"name": "rowid", "type": "int"}, {"name": "title", "type": "text"},
            {"name": "copies_foreign", "type": "integer", "references": "books"}])
        report = self.refused(source, "/spec/resources/1/name")
        issues = [issue["path"] for issue in report["issues"]]
        for key in ("4/name", "5/name", "6/references"):
            self.assertIn("/spec/resources/0/fields/" + key, issues)

    def test_forward_self_and_cyclic_references_preserve_visibility_and_nullability(self):
        source = frozen()
        books, notices = source["spec"]["resources"]
        books["fields"].extend([{"name": "notice", "type": "uuid", "references": "notices", "required": True},
                                {"name": "parent", "type": "uuid", "references": "books", "private": True}])
        notices["fields"].append({"name": "book", "type": "uuid", "references": "books"})
        grant = source["spec"]["policies"]["east"]["books"]
        grant["fields"].append("notice")
        original = copy.deepcopy(source)
        report = preflight(source, PROJECT)
        self.assertTrue(report["supported"], report["issues"])
        self.assertEqual(report["counts"]["references"], 3)
        self.assertEqual(report["inventory"]["references"], [
            "/spec/resources/0/fields/4/references", "/spec/resources/0/fields/5/references",
            "/spec/resources/1/fields/1/references"])
        profile = compile_profile(source, PROJECT)
        compiled = profile["resources"]["books"]["fields"]
        self.assertEqual(compiled["notice"], {"type": "uuid", "references": "notices", "required": True, "private": False})
        self.assertEqual(compiled["parent"], {"type": "uuid", "references": "books", "required": False, "private": True})
        self.assertEqual(profile["resources"]["notices"]["fields"]["book"],
                         {"type": "uuid", "references": "books", "required": False, "private": False})
        self.assertEqual(profile["policies"]["east"], {"books": grant})
        self.assertEqual(source, original)
        grant["fields"].append("parent")
        self.refused(source, "/spec/policies/east/books/fields/3")

    def test_reference_errors_identify_field_and_do_not_compile(self):
        cases = [
            ({"type": "uuid"}, "type", "unsupported_uuid_without_reference"),
            ({"type": "text", "references": "books"}, "references", "invalid_reference"),
            ({"type": "uuid", "references": "missing"}, "references", "unknown_reference"),
            ({"type": "uuid", "references": "books", "on_delete": "cascade"}, "on_delete", "unsupported_member"),
            ({"type": "uuid", "references": "books", "indexed": True}, "indexed", "unsupported_member"),
            ({"type": "uuid", "references": "books", "unique": True}, "unique", "unsupported_member"),
            ({"type": "uuid", "references": "books", "required": 1}, "required", "invalid_flag"),
            ({"type": "uuid", "references": "books", "nullable": True}, "nullable", "unsupported_member"),
        ]
        for ref in (None, "", 1, [], {"resource": "books"}, "Books", "books.id", "books/refs"):
            cases.append(({"type": "uuid", "references": ref}, "references", "invalid_reference"))
        for field, attr, code in cases:
            with self.subTest(field=field):
                source = frozen()
                source["spec"]["resources"][0]["fields"].append({"name": "parent", **field})
                path = "/spec/resources/0/fields/4/" + attr
                report = self.refused(source, path)
                self.assertEqual([(e["path"], e["code"]) for e in report["issues"]], [(path, code)])

    def test_fixed_uuid_match_fails_closed_without_disclosing_row_identity(self):
        source = frozen()
        source["spec"]["resources"][0]["fields"].append({"name": "notice", "type": "uuid", "references": "notices"})
        grant = source["spec"]["policies"]["east"]["books"]
        uid = "dd98e729-9e0c-4339-989c-c7f69693fe85"
        grant["match"]["notice"] = uid
        report = self.refused(source, "/spec/policies/east/books/match/notice")
        self.assertEqual([i["code"] for i in report["issues"]], ["unsupported_uuid_match"])
        self.assertNotIn(uid, str(report))

    def test_absent_grant_map_is_not_implicit_public_access(self):
        source = frozen()
        del source["spec"]["policies"]
        self.refused(source, "/spec/policies")
        self.refused(None, "")


if __name__ == "__main__":
    unittest.main()
