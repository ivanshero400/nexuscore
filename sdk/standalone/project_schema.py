"""Render the initial SQLite schema from the project's accepted deployment profile."""

import re


_NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")
_UUID = "-".join("[0-9a-f]" * n for n in (8, 4, 4, 4, 12))


def _identifier(name):
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError("Invalid compiled resource or field name")
    return f'"{name}"'


def render_schema(manifest):
    # The launcher inserts identity separately after checking this SQL's digest.
    statements = ["""CREATE TABLE nexus_project (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    project_id TEXT NOT NULL,
    definition_version INTEGER NOT NULL CHECK (definition_version > 0),
    definition_digest TEXT NOT NULL,
    manifest_sha256 TEXT NOT NULL
) STRICT, WITHOUT ROWID;""", """CREATE TABLE nexus_query_cursor (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    key BLOB NOT NULL CHECK (length(key) = 32)
) STRICT, WITHOUT ROWID;"""]
    resources = manifest["profile"]["resources"]
    for resource, definition in sorted(resources.items()):
        _identifier(resource)
        columns = [f"id TEXT COLLATE NOCASE PRIMARY KEY CHECK (length(CAST(id AS BLOB)) = 36 AND id GLOB '{_UUID}')"]
        indexes = []
        for name, field in sorted(definition["fields"].items()):
            quoted = _identifier(name)
            kind = field["type"]
            if kind != "uuid" and "references" in field:
                raise ValueError("A reference requires a UUID field")
            sql_type = {"text": "TEXT", "integer": "INTEGER", "boolean": "INTEGER", "uuid": "TEXT COLLATE NOCASE"}[kind]
            column = f"{quoted} {sql_type}"
            if field["required"]:
                column += " NOT NULL"
            if kind == "boolean":
                column += f" CHECK ({quoted} IN (0, 1))"
            elif kind == "text":
                column += f" CHECK (instr({quoted}, char(0)) = 0)"
            elif kind == "uuid":
                target = field.get("references")
                _identifier(target)
                if target not in resources:
                    raise ValueError("Unknown reference target")
                # SQLite accepts a declared target whose table occurs later in this migration.
                column += (f" CHECK ({quoted} IS NULL OR (length(CAST({quoted} AS BLOB)) = 36 AND {quoted} GLOB '{_UUID}'))"
                           f' REFERENCES "r_{target}" (id)')
                # Resource and field names can contain underscores; include the resource length for uniqueness.
                indexes.append(f'CREATE INDEX "ref_{len(resource)}_{resource}_{name}" ON "r_{resource}" ({quoted});')
            columns.append(column)
        body = ",\n    ".join(columns)
        statements.append(f'CREATE TABLE "r_{resource}" (\n    {body}\n) STRICT, WITHOUT ROWID;')
        statements.extend(indexes)
    return "\n\n".join(statements) + "\n"
