#!/usr/bin/env python3
"""Compare projected reads on the same native frozen project before and after pausing writes."""

import argparse
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import signal

from load import ConnectionSampler, host_limits
from local_client import Api, Project
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_laravel_inventory import completed, denied, execute, SPEC, WORKFLOW
from run_php_fpm_load import group_usage
from run_standalone_catalog_load import CLIENTS, LATE_LIMIT_SECONDS, QUEUE_CAPACITY, measure_arrivals


RATES = (250, 1000, 2000)
SCOPES = ("east", "west")
TARGETS = tuple(f"{replica}/{scope}" for replica in ("A", "B") for scope in SCOPES)


@contextmanager
def connect_peers(origins):
    with ExitStack() as stack:
        yield {name: stack.enter_context(closing(Api(origin))) for name, origin in origins.items()}


def stage(origins, pids, container, project_id, path, tokens, expected, rate, seconds):
    headers = {scope: {"Authorization": "Bearer " + token} for scope, token in tokens.items()}

    def read(peers, target, _sequence):
        replica, scope = target.split("/")
        status, payload, reply = peers[replica].raw_with_headers("GET", path, headers=headers[scope])
        if status != 200:
            return f"http_{status}"
        if reply.get_content_type() != "application/json" or "no-store" not in reply.get("Cache-Control", ""):
            return "invalid_headers"
        try:
            rows = json.loads(payload)
        except ValueError:
            return "invalid_json"
        if rows != expected[scope] or any(type(row["available"]) is not int for row in rows):
            return "row_field_or_balance_mismatch"
        return "valid"

    def warm(peers):
        for target in TARGETS:
            verify(read(peers, target, None) == "valid", "Projected read warm-up failed")

    connections = ConnectionSampler(container, project_id)
    connections.thread.start()
    try:
        result = measure_arrivals(origins, pids, rate, seconds, TARGETS, warm, read,
                                  sample_usage=group_usage, client_context=connect_peers)
    finally:
        connections.stop.set()
        connections.thread.join()
    verify(not connections.error and connections.samples, "Could not sample project connections")
    verify(result["sent_requests"] == result["valid_responses"] and set(result["valid_by_scope"]) == set(TARGETS),
           "Transmitted reads did not pass content checks on both replicas and seller scopes")
    result.update(project_db_peak_sampled_connections=max(connections.samples),
                  project_db_connection_samples=len(connections.samples))
    return result


def run(core, seconds):
    started = datetime.now(timezone.utc).isoformat()
    with private_database_core(core) as source, ExitStack() as stack:
        project = Project(source.base, source.admin, "stock-handoff-reads")
        stack.callback(project.editor.close)
        stack.callback(project.deploy.close)
        project.provision(json.loads(SPEC.read_bytes()))
        schema = project.editor.call("POST", project.path + "/freeze", {})
        peer, peer_process = source.start_replica()
        origins = {"A": source.base, "B": peer}
        pids = [source.process.pid, peer_process.pid]
        credentials = {s: stack.enter_context(closing(project.issue("role:" + s))).token for s in SCOPES}
        operation = stack.enter_context(closing(project.issue("operation:" + WORKFLOW))).token
        expected = {s: [] for s in SCOPES}
        for scope_index, scope in enumerate(SCOPES, 1):
            for units in (20, 30, 40):
                stock = units * scope_index
                item = project.editor.call("POST", project.data("books"),
                                           {"title": "seller private title", "shop": scope, "available": stock})
                expected[scope].append({"id": item["id"], "available": stock})
        route = project.path + "/operations/" + WORKFLOW
        item = expected["east"][0]
        previous = execute(peer, route, operation, item["id"], 2, "confirmed-before-load")
        reservation_id = completed(previous, item["id"])
        item["available"] -= 2
        for rows in expected.values():
            rows.sort(key=lambda row: row["id"])

        project_id = project.path.rsplit("/", 1)[1]
        path = project.data("books", sort="id")
        fence_path = project.path + "/write-fence"
        revision = {"definition_version": schema["version"], "definition_digest": schema["digest"]}
        state = project.editor.call("GET", fence_path)
        stages = []
        for rate, modes in zip(RATES, ((False, True), (True, False), (False, True))):
            for active in modes:
                if state["active"] != active:
                    change = {**revision, "active": active, "expected_generation": state["generation"]}
                    if not active:
                        change["fence_id"] = state["fence_id"]
                    state = project.editor.call("PUT", fence_path, change)
                with closing(Api(peer, project.editor.token)) as other:
                    verify(other.call("GET", fence_path) == state and state["active"] is active,
                           "Replicas disagree about the measured fence")
                result = stage(origins, pids, source.container, project_id, path, credentials, expected, rate, seconds)
                stages.append({"write_fence": "held" if active else "off", "generation": state["generation"], **result})

        denied(execute(source.base, route, operation, item["id"], 1, "fresh-after-load"), 409, "project_write_fenced")
        for process in (source.process, peer_process):
            process.kill()
            process.wait(timeout=6)
        restarted, _ = source.start_replica()
        with closing(Api(restarted, project.editor.token)) as editor:
            verify(editor.call("GET", "/healthz")["status"] == "ok" and editor.call("GET", fence_path) == state,
                   "Fence or availability was lost on restart")
            for s in SCOPES:
                with closing(Api(restarted, credentials[s])) as seller:
                    verify(seller.call("GET", path) == expected[s], "Restarted source disagrees with seller balances")
            ledger = editor.call("GET", project.data("reservations"))
            verify(len(ledger) == 1 and ledger[0]["book_id"] == item["id"] and ledger[0]["quantity"] == 2
                   and ledger[0]["id"] == reservation_id, "Durable ledger has unexpected purchases")
            verify(execute(restarted, route, operation, item["id"], 2, "confirmed-before-load") == previous,
                   "Restarted source lost its original receipt")
        return source.serialize_report({
            "status": "passed", "started_utc": started, "completed_utc": datetime.now(timezone.utc).isoformat(),
            "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(), "host": host_limits(),
            "workload": "GET books sorted by ID, two sellers across two native replicas, three visible rows per seller",
            "client_workers": CLIENTS, "generator_queue_capacity": QUEUE_CAPACITY,
            "drop_if_scheduler_late_ms": int(1000 * LATE_LIMIT_SECONDS), "seconds_per_stage": seconds,
            "warmup_reads_per_stage": CLIENTS * len(TARGETS), "stage_results": stages,
            "every_transmitted_read_valid": True, "post_campaign_new_purchase_http": 409,
            "source_replicas_restarted": True, "recovered_reservations": len(ledger),
            "original_receipt_replayed": True,
            "post_restart_units": {s: sum(row["available"] for row in rows) for s, rows in expected.items()}})


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--core", required=True, type=executable)
    cli.add_argument("--seconds", type=int, choices=range(1, 31), default=5)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    evidence = run(args.core, args.seconds)
    if args.output:
        args.output.write_text(evidence, encoding="utf-8")
    print(evidence, end="")
