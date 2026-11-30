"""Read a trusted key inventory and emit validated PostgreSQL COPY text rows."""

import json
import os
import re
import stat
import sys


MAX_BYTES = 1 << 20
ID = re.compile(r"[0-9a-f]{24}")
ROLE = re.compile(r"editor|deploy|scheduler|reader|writer|(?:operation|function|queue|role|cache):[a-z][a-z0-9_]{0,47}")


def unique_fields(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON field")
        obj[key] = value
    return obj


def inventory_rows(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
            raise ValueError("untrusted inventory file")
        if info.st_size > MAX_BYTES:
            raise ValueError("oversized inventory")
        data = source.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("oversized inventory")
    document = json.loads(data.decode("utf-8"), object_pairs_hook=unique_fields)
    if (not isinstance(document, dict) or set(document) != {"version", "keys"}
            or type(document["version"]) is not int or document["version"] != 1
            or not isinstance(document["keys"], list)):
        raise ValueError("invalid inventory")
    seen = set()
    rows = []
    for item in document["keys"]:
        if not isinstance(item, dict) or set(item) != {"project_id", "id", "role"}:
            raise ValueError("invalid inventory entry")
        project, ident, role = item["project_id"], item["id"], item["role"]
        if (not all(isinstance(v, str) for v in (project, ident, role))
                or not ID.fullmatch(project) or not ID.fullmatch(ident) or not ROLE.fullmatch(role)
                or ident in seen):
            raise ValueError("invalid or duplicate credential")
        seen.add(ident)
        rows.append((project, ident, role))
    return rows


if __name__ == "__main__":
    try:
        rows = inventory_rows(sys.argv[1])
    except (OSError, ValueError, RecursionError):
        sys.exit("Invalid service key inventory. Use a trusted regular UTF-8 JSON file up to 1 MiB with unique version-1 entries.")
    # All field grammars above exclude COPY delimiters and backslash escapes.
    for row in rows:
        print("\t".join(row))
