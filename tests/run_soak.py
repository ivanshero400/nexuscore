#!/usr/bin/env python3
"""Measure mixed HTTP traffic and reconcile stored rows with acknowledged inserts on an isolated frozen project."""

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import signal
import sys
import time

from load import ConnectionSampler, host_limits, proc_usage, stage
from local_client import Api, Project
from run_database_recovery import executable, interrupt, private_database_core


def verify_rows(project, client, seed_id, expected):
    query = {"resource": "items", "fields": ["id", "label"], "limit": 100}
    labels = set()
    previous = ""
    found_seed = False
    pages = 0
    while True:
        page = client.call("POST", project.path + "/query", query)
        pages += 1
        for item in page["items"]:
            row = item["data"]
            if row["id"] <= previous or row["label"] in labels:
                raise AssertionError("Duplicate label or non-increasing record ID")
            previous = row["id"]
            labels.add(row["label"])
            if row == {"id": seed_id, "label": "seed"}:
                found_seed = True
        if "next_cursor" not in page:
            break
        if not page["items"] or len(labels) >= expected:
            raise AssertionError("Unexpected continuation page")
        query["cursor"] = page["next_cursor"]
    if len(labels) != expected or not found_seed:
        raise AssertionError("Stored records do not match the successful inserts and seed")
    return {"unique_rows": len(labels), "pages": pages, "seed_verified": found_seed}


def run(core, *, ramp=False):
    rates = (500, 1500, 3000) if ramp else (800,) * 5
    seconds, workers = (20, 64) if ramp else (60, 48)
    with private_database_core(core) as fixture, ExitStack() as stack:
        start = time.monotonic()
        project = Project(fixture.base, fixture.admin, "sustained-load")
        created = time.monotonic()
        for client in (project.editor, project.deploy):
            stack.callback(client.close)
        project.provision({"resources": [{"name": "items", "fields": [
            {"name": "label", "type": "text", "required": True}]}]})
        provisioned = time.monotonic()
        project.editor.call("POST", project.path + "/freeze", {})
        if project.editor.call("GET", project.path + "/schema")["mode"] != "production":
            raise AssertionError("Expected a frozen project")
        writer = project.issue("writer")
        stack.callback(writer.close)
        seed_id = writer.call("POST", project.data("items"), {"label": "seed"})["id"]
        # Load clients open their own sockets. Release the setup connection before measuring traffic.
        writer.close()
        report = {
            "started_utc": datetime.now(timezone.utc).isoformat(),
            "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
            "host_limits": host_limits(), "workers": workers, "project_mode": "production",
            "seconds_per_window": seconds,
            "mix_percent": {"read_by_id": 70, "list_ten": 20, "insert": 10},
            "project_creation_ms": round(1000 * (created - start), 3),
            "schema_plan_apply_verify_ms": round(1000 * (provisioned - created), 3),
            "windows": [],
        }
        if ramp:
            report["target_rps_per_window"] = list(rates)
        else:
            report["target_rps"] = rates[0]
        for i, rate in enumerate(rates, start=1):
            sample = stage(project, writer.token, seed_id, rate, seconds, workers, fixture.process.pid, fixture.container)
            report["windows"].append(sample)
            print(f"Window {i}/{len(rates)}: {sample['dispatched']} dispatched, "
                  f"{sample['status_counts']} responses", file=sys.stderr, flush=True)

        expected = 1 + sum(sample["successful_insert_count"] for sample in report["windows"])
        report["readback"] = verify_rows(project, writer, seed_id, expected)
        writer.close()
        # Allow the 30-second idle timeout on the project's SQL pool to elapse.
        time.sleep(40)
        monitor = ConnectionSampler(fixture.container, project.path.rsplit("/", 1)[1])
        report["after_40s_idle"] = {"project_db_connections": monitor.sample(),
                                     "server_rss_bytes": proc_usage(fixture.process.pid)["rss_bytes"]}
        health = Api(fixture.base)
        stack.callback(health.close)
        if health.call("GET", "/healthz") != {"status": "ok"}:
            raise AssertionError("Final readiness check failed")
        if writer.call("GET", project.data("items", seed_id))["label"] != "seed":
            raise AssertionError("Project read failed after the idle period")
        stages_ok = all(
            sample["dispatched"] > 0 and sample["status_counts"] == {"200": sample["dispatched"]}
            and sample["project_db_sampling_error"] is None and sample["project_db_connection_samples"] > 0
            for sample in report["windows"]
        )
        return fixture.serialize_report(report), stages_ok


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--ramp", action="store_true", help="Run 20 seconds each at 500, 1500 and 3000 offered requests/s")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result, stages_ok = run(args.core, ramp=args.ramp)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
    if not stages_ok:
        sys.exit("A load window reported failed requests or incomplete database telemetry.")
