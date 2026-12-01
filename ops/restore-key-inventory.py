"""Validate an operator-supplied key inventory or active handoff evidence for restore."""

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


def trusted_document(path):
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
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique_fields)


def inventory_rows(path):
    document = trusted_document(path)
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


def handoff_rows(path):
    document = trusted_document(path)
    receipts = document if isinstance(document, list) else [document]
    if not receipts:
        raise ValueError("expected at least one active handoff")
    seen = set()
    rows = []
    fields = {"format", "project_id", "generation", "fence_id", "definition_version", "definition_digest", "dataset_id", "seed_sha256"}
    for receipt in receipts:
        if (not isinstance(receipt, dict) or set(receipt) != fields
                or receipt["format"] != "nexuscore.inventory-handoff.v1"):
            raise ValueError("invalid handoff receipt")
        project, gen, version = (receipt[k] for k in ("project_id", "generation", "definition_version"))
        if (not isinstance(project, str) or not ID.fullmatch(project) or project in seen
                or not isinstance(receipt["fence_id"], str) or not re.fullmatch(r"[0-9a-f]{32}", receipt["fence_id"])
                or type(gen) is not int or not 0 < gen < 1 << 63
                or type(version) is not int or not 0 < version < 1 << 31
                or any(not isinstance(receipt[k], str) or not re.fullmatch(r"[0-9a-f]{64}", receipt[k])
                       for k in ("definition_digest", "dataset_id", "seed_sha256"))):
            raise ValueError("invalid or duplicate handoff")
        seen.add(project)
        rows.append((project, str(gen), str(version), receipt["definition_digest"], receipt["fence_id"]))
    return rows


if __name__ == "__main__":
    handoffs = len(sys.argv) == 3 and sys.argv[1] == "--handoffs"
    if not handoffs and len(sys.argv) != 2:
        sys.exit("Usage: restore-key-inventory.py [--handoffs] TRUSTED_JSON_FILE")
    try:
        rows = handoff_rows(sys.argv[-1]) if handoffs else inventory_rows(sys.argv[-1])
    except (OSError, ValueError, RecursionError):
        subject = "handoff evidence" if handoffs else "service key inventory"
        sys.exit(f"Invalid {subject}. Use a trusted regular UTF-8 JSON file up to 1 MiB with unique entries.")
    for row in rows:
        print("\t".join(row))
