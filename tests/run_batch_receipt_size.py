#!/usr/bin/env python3
"""Exercise the exact native batch receipt size boundary on an isolated PostgreSQL project."""

import argparse
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import signal

from local_client import Project
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core


BUDGET = 8 << 20
CHAPTERS = 16
EDITION = (1 << 63) - 1
SPEC = {"resources": [
    {"name": "chapters", "fields": [{"name": "text", "type": "text", "required": True}]},
    {"name": "editions", "fields": [{"name": "number", "type": "integer", "required": True}]},
]}


def compact(data):
    return json.dumps(data, separators=(",", ":")).encode("ascii")


def run(core):
    with private_database_core(core) as instance, ExitStack() as clients:
        project = Project(instance.base, instance.admin, "batch-receipt-size")
        clients.callback(project.editor.close)
        clients.callback(project.deploy.close)
        project.provision(SPEC)
        project.editor.call("POST", project.path + "/freeze", {})
        writer = clients.enter_context(closing(project.issue("writer")))
        reader = clients.enter_context(closing(project.issue("reader")))

        # UUIDs have a fixed encoded length. The rest of the response uses only ASCII.
        skeleton = [{"id": "0" * 36, "number": EDITION}] + [{"text": ""} for _ in range(CHAPTERS - 1)] + [[{"text": ""}]]
        per_chapter, remainder = divmod(BUDGET - len(compact(skeleton)), CHAPTERS)
        chapters = []
        operations = [{"method": "POST", "resource": "editions", "body": {"number": EDITION}}]
        for index in range(CHAPTERS):
            length = per_chapter + (index < remainder)
            chapter = chr(ord("a") + index) * length
            chapters.append({"text": chapter})
            # The initial last chapter is one byte too long for the full receipt.
            stored = chapter + ("x" if index == CHAPTERS - 1 else "")
            row = writer.call("POST", project.data("chapters", fields="id"), {"text": stored})
            operations.append({"method": "GET", "resource": "chapters", "id": row["id"], "query": {"fields": ["text"]}})

        # The final GET uses a list projection, whose inner brackets also count.
        last_id = operations[-1].pop("id")
        operations[-1]["query"]["filter.id"] = [last_id]
        request = {"operations": operations}
        headers = {"Idempotency-Key": "edition-size-check"}
        route = project.path + "/batch"
        status, raw = writer.raw("POST", route, request, headers)
        error = json.loads(raw)
        verify(status == 413 and isinstance(error, dict) and set(error) == {"error"}
               and error["error"]["code"] == "batch_receipt_too_large" and len(raw) < 2048,
               f"Expected complete receipt-size refusal, got HTTP {status}")
        verify(reader.call("GET", project.data("editions")) == [], "Oversized receipt left a partial write")
        error_bytes = len(raw)

        last_chapter = project.data("chapters", last_id, fields="id")
        writer.call("PATCH", last_chapter, chapters[-1])
        first = writer.call("POST", route, request, headers=headers)
        editions = reader.call("GET", project.data("editions"))
        verify(len(editions) == 1 and editions[0]["number"] == EDITION, "Edition did not commit exactly once")
        verify(first == editions + chapters[:-1] + [chapters[-1:]] and len(compact(first)) == BUDGET,
               "Accepted receipt changed a field, integer precision, ordering or encoded length")

        writer.call("PATCH", last_chapter, {"text": "revised chapter"})
        verify(reader.call("GET", project.data("chapters", last_id, fields="text")) ==
               {"text": "revised chapter"}, "The independent chapter update was not visible")
        replay = writer.call("POST", route, request, headers=headers)
        verify(replay == first and type(replay[0]["number"]) is int, "Replay changed the committed result")
        verify(reader.call("GET", project.data("editions")) == editions, "Replaying a full-size receipt repeated the write")

        return instance.serialize_report({
            "status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
            "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
            "operations": len(operations), "chapter_rows": CHAPTERS,
            "oversize": {"compact_result_bytes": BUDGET + 1, "http": status, "code": error["error"]["code"],
                         "error_wire_bytes": error_bytes, "committed_editions": 0},
            "accepted": {"compact_result_bytes": BUDGET, "committed_editions_after_replay": len(editions),
                         "reused_identical_key_and_payload": True, "precision_preserved": str(EDITION),
                         "replay_preserved_original_chapters": True},
        })


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--core", type=executable, required=True)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = run(args.core)
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
