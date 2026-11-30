"""Generate a typed per-project read client from this credential's visible schema."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from nexuscore import NexusClient, NexusError


TYPES = {
    "string": ("str", "string"), "text": ("str", "string"), "uuid": ("str", "string"),
    "date": ("str", "string"), "timestamp": ("str", "string"), "datetime": ("str", "string"),
    "decimal": ("str", "string"), "numeric": ("str", "string"), "bytes": ("str", "string"),
    "binary": ("str", "string"), "integer": ("int", "number"), "int": ("int", "number"),
    "bigint": ("int", "number"), "number": ("float", "number"), "float": ("float", "number"),
    "boolean": ("bool", "boolean"), "bool": ("bool", "boolean"), "json": ("object", "JSONValue"),
    "jsonb": ("object", "JSONValue"),
}


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch("[a-z][a-z0-9_]{0,47}", value):
        raise ValueError("Invalid identifier in schema")
    return value


def resources(spec):
    found = set()
    for r in spec["resources"]:
        name = identifier(r["name"])
        if name in found:
            raise ValueError("Duplicate resource")
        found.add(name)
        fields = {"id": (*TYPES["uuid"], True)}
        for f in r["fields"]:
            key = identifier(f["name"])
            if f["type"] not in TYPES or key in fields:
                raise ValueError("Invalid field or type in schema")
            fields[key] = (*TYPES[f["type"]], f.get("required", False))
        yield name, fields


def generate(schema, language):
    spec = schema.get("spec", schema)
    definitions = list(resources(spec))
    lines = []
    if language == "python":
        lines.extend(["from typing import TypedDict", "from nexuscore import NexusClient", ""])
        for name, fields in definitions:
            lines.append(f"Row_{name} = TypedDict('Row_{name}', {{")
            lines.extend(f"    '{k}': {py_type}{'' if needed else ' | None'}," for k, (py_type, _, needed) in fields.items())
            lines.extend(["}, total=False)", ""])
        lines.append("class ProjectClient(NexusClient):")
        if not definitions:
            lines.append("    pass")
        for name, _ in definitions:
            lines.extend([f"    def list_{name}(self, query=None) -> list[Row_{name}]:",
                          f"        return self.records('{name}', query=query)", "",
                          f"    def get_{name}(self, record_id: str, query=None) -> Row_{name}:",
                          f"        return self.records('{name}', record_id=record_id, query=query)", ""])
    elif language == "typescript":
        lines.extend(['import { NexusClient } from "./index";', 'import type { Query, JSONValue } from "./index";', ""])
        for name, fields in definitions:
            lines.append(f"export interface Row_{name} {{")
            lines.extend(f"  {k}?: {ts_type}{'' if needed else ' | null'};" for k, (_, ts_type, needed) in fields.items())
            lines.extend(["}", ""])
        lines.append("export class ProjectClient extends NexusClient {")
        for name, _ in definitions:
            lines.extend([f"  list_{name}(query?: Query) {{ return this.list<Row_{name}>('{name}', query); }}",
                          f"  get_{name}(id: string, query?: Query) {{ return this.get<Row_{name}>('{name}', id, query); }}"])
        lines.append("}")
    else:
        raise ValueError("Choose python or typescript")
    return "\n".join(lines).rstrip() + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("language", choices=["python", "typescript"])
    parser.add_argument("--schema", type=Path, help="Use a local definition or schema response instead of a project credential")
    args = parser.parse_args()
    try:
        if args.schema:
            with args.schema.open(encoding="utf-8") as source:
                schema = json.load(source)
        else:
            schema = NexusClient.from_env().schema()
        print(generate(schema, args.language), end="")
    except (OSError, TypeError, KeyError, ValueError, NexusError) as exc:
        sys.exit(str(exc))
