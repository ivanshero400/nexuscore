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
) STRICT, WITHOUT ROWID;"""]
    for resource, definition in sorted(manifest["profile"]["resources"].items()):
        _identifier(resource)
        columns = [f"id TEXT COLLATE NOCASE PRIMARY KEY CHECK (length(CAST(id AS BLOB)) = 36 AND id GLOB '{_UUID}')"]
        for name, field in sorted(definition["fields"].items()):
            quoted = _identifier(name)
            kind = field["type"]
            sql_type = {"text": "TEXT", "integer": "INTEGER", "boolean": "INTEGER"}[kind]
            column = f"{quoted} {sql_type}"
            if field["required"]:
                column += " NOT NULL"
            if kind == "boolean":
                column += f" CHECK ({quoted} IN (0, 1))"
            elif kind == "text":
                column += f" CHECK (instr({quoted}, char(0)) = 0)"
            columns.append(column)
        body = ",\n    ".join(columns)
        statements.append(f'CREATE TABLE "r_{resource}" (\n    {body}\n) STRICT, WITHOUT ROWID;')
    return "\n\n".join(statements) + "\n"
