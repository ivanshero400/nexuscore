"""Generate a read-only integration test from scoped, live project OpenAPI."""
import argparse
import json
from pathlib import Path
import re

from nexuscore import NexusClient


def generate_checks(doc, resource=None):
    if not isinstance(doc, dict) or doc.get("openapi") != "3.1.0":
        raise ValueError("Expected a NexusCore OpenAPI 3.1.0 document")
    routes = []
    for path, item in doc["paths"].items():
        match = re.fullmatch(r"/data/([a-z][a-z0-9_]{0,47})", path)
        if not match or "get" not in item:
            continue
        name = match[1]
        if resource is not None and name != resource:
            continue
        schema = item["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        if schema.get("type") != "array" or schema.get("items", {}).get("$ref") != "#/components/schemas/" + name:
            raise ValueError("Resource list has an unsupported contract")
        model = doc["components"]["schemas"][name]
        if model["properties"].get("id", {}).get("format") != "uuid":
            raise ValueError("Expected record UUID contract")
        routes.append(name)
    if not routes:
        raise ValueError("No matching readable resource in this OpenAPI document")
    return """from uuid import UUID
from nexuscore import NexusClient

def main():
    core = NexusClient.from_env()
    resources = %s
    for resource in resources:
        rows = core.records(resource, query={"fields": "id", "limit": 1})
        if not isinstance(rows, list) or len(rows) > 1:
            raise AssertionError(resource + ": expected a bounded list")
        for row in rows:
            if set(row) != {"id"}:
                raise AssertionError(resource + ": invalid projection")
            UUID(row["id"])
    print(f"Passed {len(resources)} resource contracts")

if __name__ == "__main__":
    main()
""" % repr(sorted(routes))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--openapi", type=Path)
    parser.add_argument("--resource")
    args = parser.parse_args()
    if args.openapi:
        with args.openapi.open(encoding="utf-8") as file:
            doc = json.load(file)
    else:
        doc = NexusClient.from_env().openapi()
    print(generate_checks(doc, args.resource), end="")
