#!/usr/bin/env python3
"""Repeat a six-write book sale after a lost HTTP acknowledgement and an isolated PostgreSQL crash."""

import argparse
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib
import http.client
import json
from pathlib import Path
import signal
import time
import uuid

from local_client import Api, Project, local_address
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_queue_recovery import local_docker, wait_database


# The buyer's debit equals the seller credit plus the marketplace fee.
POSTINGS = (
    ("orders", "units", 1),
    ("stock_movements", "units", -1),
    ("buyer_debits", "cents", 1250),
    ("seller_credits", "cents", 1150),
    ("marketplace_fees", "cents", 100),
    ("download_rights", "copies", 1),
)


def definition():
    resources = [{"name": "books", "fields": [{"name": "title", "type": "text", "required": True}]}]
    for resource, metric, _ in POSTINGS:
        resources.append({"name": resource, "fields": [
            {"name": "book_id", "type": "uuid", "references": "books", "required": True},
            {"name": metric, "type": "integer", "required": True},
        ]})
    return {"resources": resources}


def sale(book, *, final_book=None):
    ops = [{"method": "POST", "resource": resource, "body": {"book_id": book, metric: amount}}
           for resource, metric, amount in POSTINGS]
    if final_book is not None:
        ops[-1]["body"]["book_id"] = final_book
    return {"operations": ops}


def holdings(reader, project):
    return [reader.call("GET", project.data(resource, limit=100)) for resource, _, _ in POSTINGS]


def records_match(holdings_by_resource, batches):
    for i, rows in enumerate(holdings_by_resource):
        expected = {batch[i]["id"]: batch[i] for batch in batches}
        verify(len(rows) == len(expected) and {row["id"]: row for row in rows} == expected,
               "Persisted rows differ from the committed batch results for " + POSTINGS[i][0])


def discard_response(base, token, route, body, headers, reader, project):
    # Keep the client connected without ever reading its response. A separate HTTP reader proves
    # that the server has already committed before the first client drops its connection.
    host, port = local_address(base)
    with closing(http.client.HTTPConnection(host, port, timeout=5)) as conn:
        conn.request("POST", route, body=json.dumps(body).encode(),
                     headers={**headers, "Content-Type": "application/json", "Authorization": "Bearer " + token})
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if reader.call("GET", project.data("download_rights")):
                break
            time.sleep(.025)
        else:
            raise AssertionError("Sale never became visible to the independent reader")
    committed = holdings(reader, project)
    verify(all(len(rows) == 1 for rows in committed), "First sale did not commit one row per posting")
    rows = [group[0] for group in committed]
    for op, row in zip(body["operations"], rows, strict=True):
        verify(all(row.get(k) == v for k, v in op["body"].items()), "Committed sale has an incorrect value")
    return rows


def exercise(core):
    with private_database_core(core) as fixture, ExitStack() as cleanup:
        project = Project(fixture.base, fixture.admin, "batch-replay")
        cleanup.callback(project.editor.close)
        cleanup.callback(project.deploy.close)
        version = project.provision(definition())
        writer = cleanup.enter_context(closing(project.issue("writer")))
        second = cleanup.enter_context(closing(project.issue("writer")))
        reader = cleanup.enter_context(closing(project.issue("reader")))
        frozen = project.editor.call("POST", project.path + "/freeze", {})
        revision = {"definition_version": version, "definition_digest": frozen["digest"]}
        book = writer.call("POST", project.data("books"), {"title": "The Winter Atlas"})["id"]
        body = sale(book)
        headers = {"Idempotency-Key": "book-sale-with-discarded-reply"}
        route = project.path + "/batch"

        failed = writer.call("POST", route, sale(book, final_book=str(uuid.uuid4())), headers=headers, expect=(409,))
        verify(failed["error"]["code"] == "constraint_conflict", "Final missing book did not reject the batch")
        verify(all(not rows for rows in holdings(reader, project)), "A posting survived the failed sale")
        first = discard_response(fixture.base, writer.token, route, body, headers, reader, project)
        replay = writer.call("POST", route, body, headers=headers)
        after_retry = holdings(reader, project)
        verify(replay == first, f"Retry changed the six results; {sum(map(len, after_retry))} postings persisted")
        records_match(after_retry, [first])

        changed = sale(book)
        changed["operations"][0]["body"]["units"] = 2
        conflict = writer.call("POST", route, changed, headers=headers, expect=(409,))
        verify(conflict["error"]["code"] == "idempotency_conflict", "Changed input reused a committed key")
        reader.call("POST", route, body, headers=headers, expect=(403,))
        records_match(holdings(reader, project), [first])

        fence_path = project.path + "/write-fence"
        active = project.editor.call("PUT", fence_path, {**revision, "active": True, "expected_generation": 0})
        verify(active["active"] is True and active["generation"] == 1, "Write fence did not activate")
        fresh_key = {"Idempotency-Key": "book-sale-during-fence"}
        blocked = writer.call("POST", route, body, headers=fresh_key, expect=(409,))
        verify(blocked["error"]["code"] == "project_write_fenced", "Fence admitted a new sale")
        verify(writer.call("POST", route, body, headers=headers) == first, "Fence prevented receipt recovery")
        records_match(holdings(reader, project), [first])

        fixture.process.kill()
        fixture.process.wait(timeout=8)
        fixture.crash()
        fixture.start_database()
        wait_database(local_docker(), fixture.container)
        base, _ = fixture.start_replica()
        with closing(Api(base, writer.token)) as recovered, closing(Api(base, second.token)) as other:
            verify(recovered.call("POST", route, body, headers=headers) == first,
                   "Restart changed the original six results")
            records_match(holdings(recovered, project), [first])
            restored_editor = cleanup.enter_context(closing(Api(base, project.editor.token)))
            verify(restored_editor.call("GET", fence_path) == active, "Restart changed the active fence")
            blocked = other.call("POST", route, body, headers=headers, expect=(409,))
            verify(blocked["error"]["code"] == "project_write_fenced", "Recovered fence admitted a new writer")
            records_match(holdings(recovered, project), [first])
            released = restored_editor.call("PUT", fence_path, {
                **revision, "active": False, "expected_generation": active["generation"], "fence_id": active["fence_id"],
            })
            verify(released["active"] is False and released["generation"] == 2, "Write fence was not released")
            independent = other.call("POST", route, body, headers=headers)
            verify(len(independent) == len(first) and all(orig["id"] != own["id"]
                   for orig, own in zip(first, independent, strict=True)), "Second writer inherited the first receipt")
            verify(other.call("POST", route, body, headers=headers) == independent,
                   "Second writer could not replay its own receipt")
            records_match(holdings(recovered, project), [first, independent])
            verify(recovered.call("POST", route, body, headers=headers) == first,
                   "Second writer displaced the first writer's receipt")
            final = holdings(recovered, project)
            records_match(final, [first, independent])
            totals = {}
            for rows, (resource, metric, amount) in zip(final, POSTINGS, strict=True):
                verify(all(row["book_id"] == book and row[metric] == amount for row in rows),
                       "Recovered posting has an incorrect book or amount")
                totals[resource + "_" + metric] = sum(row[metric] for row in rows)

        return fixture.serialize_report({
            "status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
            "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(), "schema_version": version,
            "writes_per_sale": len(POSTINGS), "failed_final_operation": failed["error"]["code"],
            "durable_rows_after_failure": 0, "corrected_retry_reused_key": True,
            "first_response_discarded_after_independent_commit_observation": True,
            "replayed_original_results_with_generated_ids": True, "changed_payload": conflict["error"]["code"],
            "reader_write_status": 403, "api_process_killed": True, "postgres_process_killed": True,
            "fence": {"replayed_prior_receipt": True, "fresh_request": blocked["error"]["code"],
                      "preserved_after_restart": True, "postings_while_fenced": len(first),
                      "active_generation": active["generation"], "released_generation": released["generation"]},
            "receipts_verified_after_restart": True, "independent_writer_receipts": 2,
            "final_posting_rows": sum(map(len, final)), "verified_totals": totals,
        })


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--core", required=True, type=executable)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = exercise(args.core)
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
