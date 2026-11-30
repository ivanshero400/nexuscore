#!/usr/bin/env python3
"""Verify client-directed API failover between local processes sharing one PostgreSQL server."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
import signal
import threading
import time

from local_client import Api, Project
from lost_response import drop_committed_response
from run_database_recovery import executable, interrupt, private_database_core


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def insert(api, path, key, body, barrier=None):
    if barrier is not None:
        barrier.wait(timeout=5)
    return api.call("POST", path, body, headers={"Idempotency-Key": key})


def run(core):
    with private_database_core(core) as fixture, ExitStack() as clients:
        def client(base, token):
            api = Api(base, token)
            clients.callback(api.close)
            return api

        p = Project(fixture.base, fixture.admin, "replica-failover")
        clients.callback(p.editor.close)
        clients.callback(p.deploy.close)
        spec = {"resources": [{"name": "tickets", "fields": [
            {"name": "label", "type": "text", "required": True},
            {"name": "batch", "type": "text", "required": True},
        ]}]}
        p.provision(spec)
        key = p.editor.call("POST", p.path + "/keys", {"role": "writer"})
        p.editor.call("POST", p.path + "/freeze", {})
        schema = p.editor.call("GET", p.path + "/schema")
        check(schema["mode"] == "production", "Expected a frozen project")
        peer_base, peer = fixture.start_replica()
        writer_a = client(fixture.base, key["key"])
        writer_b = client(peer_base, key["key"])
        editor_b = client(peer_base, p.editor.token)
        data = p.data("tickets")
        query = p.path + "/query"
        rows = {}
        with ThreadPoolExecutor(max_workers=2) as pool:
            for n in range(16):
                label = f"ticket-{n}"
                body = {"label": label, "batch": "race"}
                barrier = threading.Barrier(2)
                futures = [pool.submit(insert, caller, data, label, body, barrier)
                           for caller in (writer_a, writer_b)]
                first, second = [f.result(timeout=15) for f in futures]
                check(first == second and first["id"] not in rows, "Replica replay receipt mismatch")
                rows[first["id"]] = first

        request = {"resource": "tickets", "fields": ["id", "label"], "limit": 3,
                   "where": [{"field": "batch", "value": "race"}]}
        page = writer_a.call("POST", query, request)
        check("next_cursor" in page, "First API did not return a continuation")
        body = {"label": "ambiguous", "batch": "loss"}
        committed = drop_committed_response(fixture.base, key["key"], data, body, "uncertain-write")

        start = time.monotonic()
        fixture.process.kill()
        check(fixture.process.wait(timeout=5) == -signal.SIGKILL, "First core did not stop as requested")
        replay = insert(writer_b, data, "uncertain-write", body)
        elapsed_ms = round((time.monotonic() - start) * 1000, 3)
        check(replay == committed, "Surviving core returned a different receipt")
        conflict = writer_b.call("POST", data, {**body, "label": "changed"},
                                 headers={"Idempotency-Key": "uncertain-write"}, expect=(409,))
        check(conflict["error"]["code"] == "idempotency_conflict", "Unexpected conflict code")

        paged = []
        pages = 1
        while True:
            paged.extend(row["data"] for row in page["items"])
            if "next_cursor" not in page:
                break
            check(len(paged) < len(rows) and page["items"], "Cursor failed to advance")
            page = writer_b.call("POST", query, {**request, "cursor": page["next_cursor"]})
            pages += 1
        check(paged == [{"id": i, "label": rows[i]["label"]} for i in sorted(rows)],
              "Query continuation changed rows or ordering across replicas")

        rows[replay["id"]] = replay
        fresh = insert(writer_b, data, "after-loss", {"label": "new", "batch": "after"})
        rows[fresh["id"]] = fresh
        replacement_base, replacement = fixture.start_replica()
        writer_c = client(replacement_base, key["key"])
        editor_c = client(replacement_base, p.editor.token)
        for caller in (writer_b, writer_c):
            actual = caller.call("GET", p.data("tickets", limit=100))
            check(len(actual) == len(rows) == 18 and {row["id"]: row for row in actual} == rows,
                  "Record count, ID or payload differs after failover")
        check(editor_c.call("GET", p.path + "/schema") == schema, "Replacement has a different definition")
        editor_b.call("DELETE", p.path + "/keys/" + key["id"])
        for caller in (writer_b, writer_c):
            caller.call("GET", data, expect=(403,))
        check(editor_c.call("GET", p.data("tickets", fresh["id"])) == fresh,
              "Independent editor lost access on replacement")
        check(peer.poll() is None and replacement.poll() is None, "Surviving API process exited")
        return fixture.serialize_report({
            "utc": datetime.now(timezone.utc).isoformat(),
            "topology": "Two loopback API processes, one PostgreSQL primary, explicit client endpoint selection",
            "simultaneous_pairs": 16, "matching_race_receipts": 16,
            "upstream_commit_observed": True, "downstream_response_lost": True,
            "original_process_exit_signal": "SIGKILL",
            "kill_to_acknowledged_replay_ms": elapsed_ms,
            "replay_returned_identical_record": True, "changed_replay_http": 409,
            "cursor_pages": pages, "cursor_rows": len(paged),
            "verified_rows_on_each_live_replica": len(rows),
            "revoked_key_status_on_each_live_replica": 403,
            "frozen_schema_verified_on_replacement": True,
        })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args.core)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
