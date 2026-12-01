#!/usr/bin/env python3
"""Measure repeated five-table bookstore writes through two local API replicas."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import signal
from time import perf_counter

from load import percentiles, proc_usage
from local_client import Api, Project
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core

TABLES = ("orders", "order_lines", "licenses", "royalties", "fulfillments")
SPEC = {"resources": [{"name": table, "fields": [{"name": "purchase", "type": "integer", "required": True}]}
                      for table in TABLES]}


def run_stage(origins, processes, admin, workers, purchases, tries):
    project = Project(origins[0], admin, "checkout-retries")
    with ExitStack() as clients:
        clients.enter_context(closing(project.editor))
        clients.enter_context(closing(project.deploy))
        project.provision(SPEC)
        project.editor.call("POST", project.path + "/freeze", {})
        writer = clients.enter_context(closing(project.issue("writer")))
        path = project.path + "/batch"

        def submit(job):
            purchase, attempt = job
            origin = origins[(purchase + attempt) % len(origins)]
            ops = [{"method": "POST", "resource": table, "body": {"purchase": purchase}} for table in TABLES]
            with closing(Api(origin, writer.token)) as api:
                started = perf_counter()
                status, raw = api.raw("POST", path, {"operations": ops}, {"Idempotency-Key": f"purchase-{purchase}"})
                elapsed = perf_counter() - started
            rows = json.loads(raw)
            verify(status == 200 and isinstance(rows, list) and len(rows) == len(TABLES), "Incomplete batch response")
            verify(all(row["purchase"] == purchase for row in rows), "Unexpected purchase in response")
            return purchase, tuple(row["id"] for row in rows), elapsed

        jobs = [(purchase, attempt) for purchase in range(purchases) for attempt in range(tries)]
        before = [proc_usage(proc.pid) for proc in processes]
        start = perf_counter()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            responses = list(pool.map(submit, jobs))
        duration = perf_counter() - start
        after = [proc_usage(proc.pid) for proc in processes]
        receipts = defaultdict(set)
        for purchase, ids, _ in responses:
            receipts[purchase].add(ids)
        persisted = {}
        receipts_match = True
        for index, table in enumerate(TABLES):
            visible = set()
            offset = 0
            while True:
                rows = writer.call("GET", project.data(table, fields="id,purchase", sort="id", limit=200, offset=offset))
                visible.update((row["purchase"], row["id"]) for row in rows)
                offset += len(rows)
                if len(rows) < 200:
                    break
            returned = {(purchase, ids[index]) for purchase, ids, _ in responses}
            receipts_match &= visible == returned
            persisted[table] = offset
        histogram = Counter(len(values) for values in receipts.values())
        return {"workers": workers, "replicas": len(origins), "purchases": purchases, "attempts_per_purchase": tries,
                "requests_completed": len(responses), "elapsed_seconds": round(duration, 4),
                "requests_per_second": round(len(responses) / duration, 2),
                "http_latency_ms": percentiles([elapsed for _, _, elapsed in responses]),
                "api_cpu_seconds": round(sum(b["cpu_seconds"] - a["cpu_seconds"] for a, b in zip(before, after)), 3),
                "api_rss_bytes_after": [sample["rss_bytes"] for sample in after],
                "purchase_count_by_distinct_receipt_count": dict(sorted(histogram.items())),
                "persisted_rows_by_table": persisted, "all_returned_ids_match_stored_rows": receipts_match,
                "passed": receipts_match and histogram == {1: purchases} and all(n == purchases for n in persisted.values())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--purchases", default=24, type=int)
    parser.add_argument("--tries", default=3, type=int)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not (1 <= args.purchases <= 2000 and 2 <= args.tries <= 8):
        parser.error("Use 1–2,000 purchases and 2–8 tries per stage")
    with private_database_core(args.core) as fixture:
        second, process = fixture.start_replica()
        stages = [run_stage([fixture.base, second], [fixture.process, process], fixture.admin,
                            workers, args.purchases, args.tries) for workers in (1, 8, 24)]
    passed = all(stage["passed"] for stage in stages)
    result = {"status": "passed" if passed else "duplicate_or_inconsistent_writes",
              "completed_utc": datetime.now(timezone.utc).isoformat(),
              "core_sha256": hashlib.sha256(Path(args.core).read_bytes()).hexdigest(), "stages": stages}
    encoded = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")
    return 0 if passed else 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
