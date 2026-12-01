"""Compile a frozen, two-step inventory reservation into a standalone operation."""

import re
from uuid import UUID

from export_flask import ExportError, valid_project_id


NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")
STABLE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
RESERVED_FIELDS = {"id", "tableoid", "xmin", "xmax", "cmin", "cmax", "ctid"}
INTEGERS = ("integer", "int", "bigint")
TEXT = ("text", "string")
METADATA_TYPES = (*TEXT, *INTEGERS, "uuid", "boolean", "bool")


def require(condition, message):
    if not condition:
        raise ExportError(message)


def identifier(name):
    require(isinstance(name, str) and NAME.fullmatch(name), "Invalid inventory profile identifier.")
    return name


def members(obj, required, optional=()):
    require(isinstance(obj, dict) and required <= obj.keys() <= required.union(optional),
            "The inventory profile contains missing or unsupported members.")


def named_members(entries, required, optional, limit):
    require(isinstance(entries, list) and 1 <= len(entries) <= limit, "Invalid resource or field list.")
    by_name = {}
    stable_ids = set()
    for entry in entries:
        members(entry, required, optional)
        name = identifier(entry["name"])
        require(name not in by_name, "Duplicate resource or field name.")
        if "id" in entry:
            stable = entry["id"]
            require(isinstance(stable, str) and STABLE_ID.fullmatch(stable) and stable not in stable_ids,
                    "Invalid or duplicate stable resource or field ID.")
            stable_ids.add(stable)
        by_name[name] = entry
    return by_name


def resource_fields(resource):
    fields = named_members(resource["fields"], {"name", "type"}, {"id", "required", "indexed", "private", "references"}, 128)
    for name, field in fields.items():
        require(name not in RESERVED_FIELDS and field["type"] in METADATA_TYPES,
                "Unsupported inventory resource field.")
        for flag in ("required", "indexed", "private"):
            require(flag not in field or type(field[flag]) is bool, "Invalid resource field flag.")
        if "references" in field:
            identifier(field["references"])
            require(field["type"] == "uuid", "A resource reference must use UUID type.")
    return fields


def workflow_steps(operation):
    members(operation, {"inputs", "steps"})
    inputs = operation["inputs"]
    require(isinstance(inputs, dict) and len(inputs) == 2, "Expected exactly one item and one quantity input.")
    for name in inputs:
        identifier(name)
    items = [name for name, kind in inputs.items() if kind == "uuid"]
    amounts = [name for name, kind in inputs.items() if kind == "positive_integer"]
    require(len(items) == len(amounts) == 1, "Expected one UUID input and one positive integer input.")
    item, amount = items[0], amounts[0]

    steps = operation["steps"]
    require(isinstance(steps, list) and len(steps) == 2, "Expected an inventory decrement followed by one insert.")
    take, insert = steps
    members(take, {"name", "op", "resource", "id", "take"})
    members(insert, {"name", "op", "resource", "set"})
    require(identifier(take["name"]) != identifier(insert["name"]), "Inventory step names must be distinct.")
    require(identifier(take["resource"]) != identifier(insert["resource"]), "Expected two distinct resources.")
    require(take["op"] == "update" and take["id"] == "$in." + item and insert["op"] == "insert",
            "Unexpected operation or item ID source.")
    decrement = take["take"]
    require(isinstance(decrement, dict) and len(decrement) == 1, "Expected a single stock decrement.")
    stock, value = next(iter(decrement.items()))
    identifier(stock)
    require(value == "$in." + amount, "Stock decrement must use the declared quantity.")
    return item, amount, take, insert, stock


def catalog_grants(policies, stock_resource, stock, fields):
    require(isinstance(policies, dict) and 1 <= len(policies) <= 64, "Expected named scoped stock read grants.")
    for role, grants in policies.items():
        identifier(role)
        members(grants, {stock_resource})
        grant = grants[stock_resource]
        members(grant, {"methods", "fields", "match"})
        require(grant["methods"] == ["GET"] and grant["fields"] == [stock],
                "Inventory grants must expose only the stock count for reading.")
        match = grant["match"]
        require(isinstance(match, dict) and len(match) == 1, "Expected a fixed seller equality predicate.")
        column, value = next(iter(match.items()))
        kind = fields.get(column, {}).get("type")
        require(column != stock and kind in (*TEXT, "uuid") and isinstance(value, str) and value != "",
                "Expected a fixed seller text or UUID predicate on a stock metadata field.")
        if kind == "uuid":
            try:
                parsed = UUID(value)
            except ValueError:
                raise ExportError("Invalid seller UUID predicate.") from None
            require(str(parsed) == value.lower(), "Invalid seller UUID predicate.")


def compile_profile(schema, project_id, workflow_name):
    """Return the executable field mapping for the supported frozen source definition."""
    require(isinstance(project_id, str), "Invalid source project ID.")
    valid_project_id(project_id)
    identifier(workflow_name)
    members(schema, {"mode", "version", "digest", "spec"}, {"release_target", "project_id", "id"})
    require(schema["mode"] == "production" and type(schema["version"]) is int and 1 <= schema["version"] < (1 << 63),
            "Export requires a versioned, frozen source definition.")
    require(isinstance(schema["digest"], str) and re.fullmatch(r"[0-9a-f]{64}", schema["digest"]),
            "Invalid source definition digest.")
    require(all(schema.get(key, project_id) == project_id for key in ("project_id", "id")),
            "Source schema does not match the project ID.")
    require(schema.get("release_target", "production") in ("staging", "production"), "Unknown source release target.")

    spec = schema["spec"]
    members(spec, {"resources", "workflows", "policies"})
    members(spec["workflows"], {workflow_name})
    item, amount, take, insert, stock = workflow_steps(spec["workflows"][workflow_name])
    resources = named_members(spec["resources"], {"name", "fields"}, {"id"}, 2)
    require(resources.keys() == {take["resource"], insert["resource"]}, "Expected the stock and reservation resources.")
    inventory = resource_fields(resources[take["resource"]])
    stock_field = inventory.get(stock, {})
    require(stock_field.get("type") in INTEGERS and stock_field.get("required") and not stock_field.get("private")
            and all("references" not in field for field in inventory.values()),
            "Expected a required public integer stock field and simple inventory metadata.")

    fields = resource_fields(resources[insert["resource"]])
    assignments = insert["set"]
    require(isinstance(assignments, dict) and len(fields) == 2 and assignments.keys() == fields.keys(),
            "A reservation must insert exactly its item reference and quantity.")
    reference = "$step." + take["name"]
    quantity = "$in." + amount
    refs = [f for f in fields.values() if assignments[f["name"]] == reference]
    amounts = [f for f in fields.values() if assignments[f["name"]] == quantity]
    require(len(refs) == len(amounts) == 1 and refs[0].get("references") == take["resource"]
            and amounts[0]["type"] in INTEGERS and all(f.get("required") for f in fields.values()),
            "Reservation fields must be a required reference to the decremented item and its exact integer quantity.")
    catalog_grants(spec["policies"], take["resource"], stock, inventory)
    return {"operation": workflow_name, "item_input": item, "quantity_input": amount, "take_step": take["name"],
            "insert_step": insert["name"], "stock_resource": take["resource"], "stock_field": stock}
