import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from inventory_profile import ExportError, compile_profile


PROJECT = "1234567890abcdef12345678"


def schema():
    return {"mode": "production", "release_target": "production", "version": 3, "digest": "a" * 64, "spec": {
        "resources": [
            {"name": "editions", "id": "stable-stock", "fields": [
                {"name": "remaining", "type": "integer", "required": True, "id": "stable-quantity"},
                {"name": "publisher", "type": "text", "required": True, "private": True},
                {"name": "title", "type": "text", "indexed": True},
            ]},
            {"name": "holds", "fields": [
                {"name": "edition_id", "type": "uuid", "references": "editions", "required": True},
                {"name": "copies", "type": "integer", "required": True},
            ]},
        ],
        "workflows": {"hold": {"inputs": {"edition": "uuid", "count": "positive_integer"}, "steps": [
            {"name": "decrement", "op": "update", "resource": "editions", "id": "$in.edition", "take": {"remaining": "$in.count"}},
            {"name": "write_hold", "op": "insert", "resource": "holds", "set": {"edition_id": "$step.decrement", "copies": "$in.count"}},
        ]}},
        "policies": {alias: {"editions": {"methods": ["GET"], "fields": ["remaining"], "match": {"publisher": seller}}}
                     for alias, seller in (("east", "East Press"), ("west", "West Press"))},
    }}


def compile_source(source):
    return compile_profile(source, PROJECT, "hold")


def assign(source, path, value):
    node = source
    for segment in path[:-1]:
        node = node[segment]
    node[path[-1]] = value


class InventoryProfileTests(unittest.TestCase):
    def test_native_definition_maps_declared_names(self):
        source = schema()
        original = copy.deepcopy(source)
        self.assertEqual(compile_source(source), {
            "operation": "hold", "item_input": "edition", "quantity_input": "count",
            "take_step": "decrement", "insert_step": "write_hold",
            "stock_resource": "editions", "stock_field": "remaining",
        })
        self.assertEqual(source, original)

    def test_equivalent_native_integer_aliases_uuid_partition_and_field_order(self):
        source = schema()
        source["release_target"] = "staging"
        stock, holds = source["spec"]["resources"]
        stock["fields"][0]["type"] = "bigint"
        stock["fields"][1]["type"] = "uuid"
        holds["fields"][1]["type"] = "int"
        holds["fields"].reverse()
        source["spec"]["resources"].reverse()
        for alias, grants in source["spec"]["policies"].items():
            grants["editions"]["match"]["publisher"] = ("a" if alias == "east" else "b") * 8 + "-1111-2222-3333-444444444444"
        self.assertEqual(compile_source(source)["stock_field"], "remaining")

    def test_unsupported_project_and_workflow_constructs_are_refused(self):
        op = ("spec", "workflows", "hold")
        take = (*op, "steps", 0)
        insert = (*op, "steps", 1)
        self.assert_refused([
            (("mode",), "development"), (("version",), True), (("version",), 0), (("digest",), "not-a-digest"),
            (("project_id",), "f" * 24), (("release_target",), "unknown"),
            (("spec", "triggers"), {"after_hold": {}}), (("spec", "schedules"), {"expire": {}}),
            (("spec", "functions"), {"on_hold": {}}), (("spec", "session_access"), "assigned_role"),
            (("spec", "unrecognized"), {"private": True}), (("spec", "workflows", "cancel"), {}),
            ((*op, "inputs", "count"), "integer"), ((*op, "inputs", "third"), "uuid"),
            ((*op, "steps"), []), ((*op, "steps"), schema()["spec"]["workflows"]["hold"]["steps"] * 2),
            ((*take, "resource"), "holds"), ((*take, "name"), "write_hold"), ((*take, "op"), "insert"),
            ((*take, "when"), {"state": "published"}), ((*take, "if"), {"count": 1}),
            ((*take, "set"), {"remaining": 0}), ((*take, "id"), "$in.count"),
            ((*take, "take"), {"remaining": 1}), ((*take, "take"), {"remaining": "$in.count", "copies": "$in.count"}),
            ((*insert, "if"), {"count": 2}), ((*insert, "op"), "update"),
            ((*insert, "set", "edition_id"), "$in.edition"), ((*insert, "set", "copies"), 1),
        ])

    def test_unsupported_resources_fields_and_constraints_are_refused(self):
        inventory = ("spec", "resources", 0)
        stock = (*inventory, "fields", 0)
        publisher = (*inventory, "fields", 1)
        holds = ("spec", "resources", 1)
        foreign_key = (*holds, "fields", 0)
        quantity = (*holds, "fields", 1)
        self.assert_refused([
            ((*inventory, "owner_field"), "publisher"), ((*inventory, "realtime"), True),
            ((*holds, "indexes"), [{"fields": ["edition_id"], "unique": True}]),
            ((*holds, "id"), "stable-stock"), ((*inventory, "id"), {"invalid": True}),
            ((*stock, "unique"), True), ((*stock, "private"), True), ((*stock, "type"), "decimal"),
            ((*stock, "required"), False), ((*stock, "required"), "true"), ((*stock, "name"), "id"),
            ((*publisher, "name"), "remaining"), ((*publisher, "id"), "stable-quantity"),
            ((*foreign_key, "references"), "holds"), ((*foreign_key, "type"), "text"),
            ((*foreign_key, "required"), False), ((*quantity, "type"), "text"), ((*quantity, "unique"), True),
            ((*quantity, "required"), False), ((*quantity, "unknown_check"), "positive"),
            ((*holds, "fields"), schema()["spec"]["resources"][1]["fields"] + [{"name": "state", "type": "text"}]),
            (("spec", "resources"), schema()["spec"]["resources"] + [{"name": "other", "fields": []}]),
        ])

    def test_unsupported_or_mutable_seller_policies_are_refused(self):
        grant = ("spec", "policies", "west", "editions")
        self.assert_refused([
            (("spec", "policies"), {}), (("spec", "policies", "west", "holds"), {}),
            ((*grant, "methods"), ["GET", "POST"]), ((*grant, "fields"), ["remaining", "title"]),
            ((*grant, "filters"), {"field": "title"}), ((*grant, "match"), {}),
            ((*grant, "match"), {"future_owner": "east"}), ((*grant, "match"), {"remaining": 1}),
            ((*grant, "match"), {"publisher": "x", "title": "y"}), ((*grant, "match"), {"publisher": True}),
            (("spec", "resources", 0, "fields", 1, "type"), "uuid"),
        ])

    def assert_refused(self, cases):
        for path, value in cases:
            with self.subTest(path=path, value=value):
                source = schema()
                assign(source, path, value)
                with self.assertRaises(ExportError):
                    compile_source(source)
