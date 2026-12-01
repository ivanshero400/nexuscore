#!/usr/bin/env python3
"""Check scoped catalog snapshot admission, exact limits and atomic reads over loopback HTTP."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import secrets
import signal
import subprocess
import threading
import time

from local_client import Api, Project
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_queue_recovery import local_docker


ROW_LIMIT = 2000
BYTE_LIMIT = 8 << 20
PRIVATE_NOTE = "fixture note outside every catalog grant"

SPEC = {
    "resources": [
        {"name": "books", "fields": [
            {"name": "title", "type": "text", "required": True},
            {"name": "edition", "type": "integer", "required": True},
            {"name": "published", "type": "boolean", "required": True},
            {"name": "private_note", "type": "text", "private": True},
        ]},
        {"name": "descriptions", "fields": [{"name": "body", "type": "text", "required": True}]},
    ],
    "policies": {
        "catalog": {
            "books": {"methods": ["GET"], "fields": ["title", "edition"], "match": {"published": True}},
            "descriptions": {"methods": ["GET"], "fields": ["body"]},
        },
        "unpublished": {"books": {"methods": ["GET"], "fields": ["title"], "match": {"published": False}}},
        "intake": {"books": {"methods": ["POST"], "fields": ["title", "edition", "published"]}},
    },
}


def refusal(client, path, expected_status, expected_code):
    status, raw = client.raw("GET", path)
    verify(status == expected_status, f"Snapshot refusal returned {status}, expected {expected_status}")
    data = json.loads(raw)
    verify(set(data) == {"error"} and data["error"]["code"] == expected_code,
           f"Expected only a {expected_code} error envelope")
    return {"http": status, "code": data["error"]["code"]}


def ordinary_rows(project):
    """Create each test book through the source batch API, retaining its acknowledged ID and title."""
    expected = {}
    for start in range(0, ROW_LIMIT, 50):
        batch = [{"method": "POST", "resource": "books", "body": {
            "title": f"Title {index}", "edition": 0, "published": True, "private_note": PRIVATE_NOTE,
        }} for index in range(start, min(start + 50, ROW_LIMIT))]
        rows = project.editor.call("POST", project.path + "/batch", {"operations": batch})
        verify(len(rows) == len(batch), "Batch acknowledgement count differs from submitted books")
        for operation, row in zip(batch, rows):
            verify(row["title"] == operation["body"]["title"] and row["id"] not in expected,
                   "Inserted book does not match the acknowledgement")
            expected[row["id"]] = row["title"]
    return expected


def atomic_reads(project, scope, route, ids):
    # Bookend the ordered result so separate read transactions on later pages
    # can disagree when a writer commits its two-row batch.
    pair = (ids[0], ids[-1])
    stop, first_ack = threading.Event(), threading.Event()

    def write():
        acks = []
        with closing(Api(project.base, project.editor.token)) as writer:
            while not stop.is_set() and len(acks) < 1024:
                edition = len(acks) + 1
                operations = [{"resource": "books", "method": "PATCH", "id": rid, "body": {"edition": edition}}
                              for rid in pair]
                reply = writer.call("POST", project.path + "/batch", {"operations": operations})
                verify([row["edition"] for row in reply] == [edition, edition], "Atomic pair update failed")
                acks.append(time.monotonic_ns())
                first_ack.set()
        return acks

    reads = []
    with ThreadPoolExecutor(max_workers=1) as executor:
        writes = executor.submit(write)
        try:
            if not first_ack.wait(10):
                if writes.done():
                    writes.result()
                raise AssertionError("No atomic batch acknowledged before snapshot reads")
            for _ in range(12):
                start = time.monotonic_ns()
                page = scope.call("GET", route)["rows"]
                end = time.monotonic_ns()
                verify(len(page) == ROW_LIMIT and (page[0]["id"], page[-1]["id"]) == pair,
                       "Snapshot lost its first or last book")
                edition = page[0]["edition"]
                verify(edition > 0 and page[-1]["edition"] == edition, "Snapshot split an atomic book update")
                reads.append((start, end, edition))
        finally:
            stop.set()
        acks = writes.result(timeout=15)
    overlap = sum(any(begin < ack < end for ack in acks) for begin, end, _ in reads)
    verify(overlap and len({edition for _, _, edition in reads}) >= 2,
           "Fixture did not observe changing editions and overlapping writer acknowledgements")
    latest = scope.call("GET", route)["rows"]
    verify(latest[0]["edition"] == latest[-1]["edition"] == len(acks), "Final acknowledged edition is missing")
    return {"full_snapshots": len(reads), "matching_bookends": len(reads), "committed_two_row_batches": len(acks),
            "snapshots_with_a_batch_ack_during_http_request": overlap,
            "distinct_editions_observed": len({edition for _, _, edition in reads})}


def byte_boundary(project, catalog, route):
    # Adjust one row to the measured wire size instead of estimating JSON punctuation.
    body = "x" * 500_000
    for _ in range(16):
        project.editor.call("POST", project.data("descriptions"), {"body": body})
    anchor = project.editor.call("POST", project.data("descriptions"), {"body": ""})["id"]
    status, initial = catalog.raw("GET", route)
    verify(status == 200, "The calibration catalog unexpectedly exceeded the limit")
    delta = BYTE_LIMIT - len(initial)
    verify(0 < delta < 500_000, "Unexpected encoded calibration size")
    project.editor.call("PATCH", project.data("descriptions", anchor), {"body": "z" * delta})
    status, exact = catalog.raw("GET", route)
    verify(status == 200 and len(exact) == BYTE_LIMIT, "Exactly 8 MiB did not succeed")
    rows = json.loads(exact)["rows"]
    verify(len(rows) == 17 and [row["body"] for row in rows if row["id"] == anchor] == ["z" * delta],
           "Exact-size success lost catalog bytes")
    project.editor.call("PATCH", project.data("descriptions", anchor), {"body": "z" * (delta + 1)})
    oversized = refusal(catalog, route, 413, "catalog_snapshot_limit")
    project.editor.call("PATCH", project.data("descriptions", anchor), {"body": ""})
    status, recovered = catalog.raw("GET", route)
    verify(status == 200 and recovered == initial, "Reducing the projection did not restore the identical snapshot")
    return {"exact_bytes": len(exact), "exact_http": 200, "one_byte_over": oversized,
            "recovered_bytes": len(recovered), "recovered_matches_initial": True}


def future_policy(fixture, project):
    # Public schema validation cannot install this forward-version grant. Change
    # one isolated fixture's stored definition, then restore the known document.
    project.editor.call("POST", project.path + "/freeze", {})
    route = project.path + "/catalog/books/snapshot"
    command = [*local_docker(), "exec", "-i", "--user", "postgres", fixture.container,
               "psql", "-XqAtw", "-U", "postgres", "-d", "nx_" + project.path.rsplit("/", 1)[1],
               "-v", "ON_ERROR_STOP=1"]

    def sql(statement):
        return subprocess.run(command, input=statement, capture_output=True, text=True,
                              check=True, timeout=15).stdout.strip()

    checksum = "SELECT md5(spec::text) FROM nexus.state WHERE singleton"
    with closing(project.issue("role:catalog")) as scoped:
        baseline = scoped.call("GET", route)
        original = sql(checksum)
        verify(len(original) == 32, "Missing fixture source definition")
        changed = sql("""UPDATE nexus.state SET spec = jsonb_set(spec,
            '{policies,catalog,books,future_condition}', '"fixture-only"'::jsonb)
            WHERE singleton AND NOT ((spec #> '{policies,catalog,books}') ? 'future_condition')
            RETURNING spec #>> '{policies,catalog,books,future_condition}'""")
        try:
            verify(changed == "fixture-only", "Forward-version grant fixture was not installed")
            denied = refusal(scoped, route, 409, "catalog_unsupported_policy")
        finally:
            sql("""UPDATE nexus.state SET spec = spec #- '{policies,catalog,books,future_condition}'
                   WHERE singleton AND spec #>> '{policies,catalog,books,future_condition}' = 'fixture-only'""")
        verify(sql(checksum) == original and scoped.call("GET", route) == baseline,
               "Restoring the definition did not restore the original scope")
        with closing(Api(fixture.base)) as probe:
            verify(probe.call("GET", "/healthz") == {"status": "ok"}, "Fixture core unhealthy after restoring grant")
    return {"fixture": "one additional stored grant member in a separate test project via PostgreSQL",
            "unsupported": denied, "original_definition_and_snapshot_restored": True, "core_health_http": 200}


def exercise(fixture):
    project = Project(fixture.base, fixture.admin, "catalog-admission")
    other = Project(fixture.base, fixture.admin, "other-catalog")
    with ExitStack() as clients:
        for client in (project.editor, project.deploy, other.editor, other.deploy):
            clients.enter_context(closing(client))

        def managed(client):
            return clients.enter_context(closing(client))

        project.provision(SPEC)
        other.provision(SPEC)
        route = project.path + "/catalog/books/snapshot"
        catalog = managed(project.issue("role:catalog"))
        draft = managed(project.issue("role:unpublished"))
        denials = {"development": refusal(catalog, route, 409, "catalog_not_frozen")}
        frozen = project.editor.call("POST", project.path + "/freeze", {})
        for label, client in (
                ("instance_admin", managed(Api(fixture.base, fixture.admin))), ("editor", project.editor),
                ("deploy", project.deploy), ("reader", managed(project.issue("reader"))),
                ("writer", managed(project.issue("writer"))), ("post_only", managed(project.issue("role:intake"))),
                ("other_project", managed(other.issue("role:catalog"))), ("missing_bearer", managed(Api(fixture.base))),
                ("unknown_bearer", managed(Api(fixture.base, secrets.token_hex(32))))):
            denials[label] = refusal(client, route, 403, "forbidden")
        credential = project.editor.call("POST", project.path + "/keys", {"role": "role:catalog"})
        retiring = managed(Api(fixture.base, credential["key"]))
        verify(retiring.call("GET", route)["rows"] == [], "Expected initial empty catalog")
        project.editor.call("DELETE", project.path + "/keys/" + credential["id"])
        denials["revoked"] = refusal(retiring, route, 403, "forbidden")
        denials["query"] = refusal(catalog, route + "?limit=3", 400, "invalid_request")
        denials["no_resource_grant"] = refusal(draft, project.path + "/catalog/descriptions/snapshot", 403, "forbidden")

        denied_row = project.editor.call("POST", project.data("books"), {
            "title": "Only in the unpublished catalog", "edition": 0, "published": False, "private_note": PRIVATE_NOTE})
        expected = ordinary_rows(project)
        selected = catalog.call("GET", route)
        verify(selected["format"] == "nexuscore.catalog-scope.v1" and selected["resource"] == "books"
               and selected["project_id"] == project.path.rsplit("/", 1)[1]
               and selected["definition_version"] == frozen["version"] and selected["definition_digest"] == frozen["digest"],
               "Snapshot provenance disagrees with the authorized source")
        ids = sorted(expected)
        verify(selected["fields"] == ["id", "title", "edition"], "Snapshot widened the named field grant")
        verify(selected["rows"] == [{"id": rid, "title": expected[rid], "edition": 0} for rid in ids],
               "Exact-limit catalog differs from the records acknowledged by the API")
        concurrency = atomic_reads(project, catalog, route, ids)
        extra = project.editor.call("POST", project.data("books"), {
            "title": "One beyond the row limit", "edition": 0, "published": True})
        over = refusal(catalog, route, 413, "catalog_snapshot_limit")
        verify(draft.call("GET", route)["rows"] == [{"id": denied_row["id"], "title": denied_row["title"]}],
               "The over-limit public scope affected the restricted scope")
        project.editor.call("DELETE", project.data("books", extra["id"]))
        verify([r["id"] for r in catalog.call("GET", route)["rows"]] == ids,
               "Reducing eligible rows did not restore the original catalog")
        sizes = byte_boundary(project, catalog, project.path + "/catalog/descriptions/snapshot")
        unsupported = future_policy(fixture, other)
        return {"forward_policy": unsupported, "refusals": denials, "row_boundary": {"exact_eligible": len(ids), "excluded_unpublished": 1,
                "exact_http": 200, "one_row_over": over, "neighbor_scope_http": 200, "restored_exact_ids": True},
                "concurrency": concurrency, "wire_boundary": sizes}


def run(core):
    started = datetime.now(timezone.utc).isoformat()
    with private_database_core(core) as fixture:
        result = exercise(fixture)
        result.update({"status": "passed", "started_utc": started, "completed_utc": datetime.now(timezone.utc).isoformat(),
                       "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
                       "data_setup": "HTTP project, schema, record and batch endpoints"})
        return fixture.serialize_report(result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = run(args.core)
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
