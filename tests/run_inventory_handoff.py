#!/usr/bin/env python3
"""Race native writers on two API replicas with a stock handoff, interrupt capture, then purchase on independent Laravel."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from local_client import Api, Project, local_address
from lost_response import drop_committed_response
from php_catalog_fixture import install_laravel
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_laravel_inventory import completed, denied, execute, init, ROOT, SPEC, WORKFLOW
from run_php_fpm_catalog import fpm_catalog_app
from run_queue_recovery import local_docker
from run_standalone_catalog import private_json
from run_standalone_flask import clean_env, inspect_bundle
from run_standalone_php_catalog import publish_example


OPENING = {"east": 400, "west": 500}
CLIENTS, REQUESTS = 6, 20
FENCED = "project_write_fenced"


@dataclass(frozen=True)
class Purchase:
    scope: str
    quantity: int
    started: float
    finished: float
    result: tuple


def json_request(client, method, path, body=None):
    status, raw = client.raw(method, path, body)
    return status, json.loads(raw)


def latency_ms(calls):
    observed = sorted((end - start) * 1000 for start, end, _ in calls)
    return {label: round(observed[math.ceil(p * len(observed)) - 1], 3)
            for label, p in (("p50", .50), ("p95", .95), ("p99", .99), ("max", 1.0))}


def reserve_during_fence(origins, path, operation_key, scoped, items, opening, editor, transition):
    gate = threading.Barrier(CLIENTS + 1)
    observed = threading.Event()
    route = path + "/operations/" + WORKFLOW

    def writer(index):
        gate.wait(timeout=8)
        rows = []
        for serial in range(REQUESTS):
            scope = ("east", "west")[(index + serial) % 2]
            quantity, key = 1 + serial % 3, str(uuid4())
            started = time.monotonic()
            result = execute(origins[index % len(origins)], route, operation_key, items[scope], quantity, key)
            rows.append(Purchase(scope, quantity, started, time.monotonic(), result))
            if serial == 1 and result[0] == 200:
                observed.set()
        return rows

    done = threading.Event()
    warm = {label: threading.Event() for label in (*scoped, "health")}

    def reader(label):
        # One thread owns its connection. Its final read starts after the writers finish.
        calls = []
        index = 1 if label == "west" else 0
        with closing(Api(origins[index], scoped.get(label))) as client:
            while True:
                final = done.is_set()
                begin = time.monotonic()
                if label == "health":
                    verify(client.call("GET", "/healthz")["status"] == "ok", "Source failed a healthy read")
                    units = None
                else:
                    rows = client.call("GET", path + "/data/books")
                    verify(len(rows) == 1 and set(rows[0]) == {"id", "available"} and
                           rows[0]["id"] == items[label] and type(rows[0]["available"]) is int,
                           "Market read did not respect the seller scope")
                    units = rows[0]["available"]
                    previous = calls[-1][2] if calls else opening[label]
                    verify(0 <= units <= previous, "Buyer debits did not produce monotonic stock reads")
                calls.append((begin, time.monotonic(), units))
                warm[label].set()
                if final:
                    return calls
                # Cap offered read load independently of HTTP keep-alive and machine speed.
                done.wait(.003)

    with ThreadPoolExecutor(max_workers=CLIENTS + len(warm)) as pool:
        readers = {label: pool.submit(reader, label) for label in warm}
        tasks = [pool.submit(writer, index) for index in range(CLIENTS)]
        try:
            verify(all(event.wait(8) for event in warm.values()), "Source readers did not start")
            gate.wait(timeout=8)
            verify(observed.wait(10), "Native writers did not begin making purchases")
            started = time.monotonic()
            active = editor.call("PUT", path + "/write-fence", transition)
            acknowledged = time.monotonic()
            attempts = [row for task in tasks for row in task.result(timeout=45)]
        finally:
            done.set()
        reads = {label: task.result(timeout=12) for label, task in readers.items()}
    receipts = {}
    balances = opening.copy()
    rejected = 0
    for row in attempts:
        if row.result[0] == 200:
            verify(row.started < acknowledged, "A purchase started after acknowledgement committed in the source")
            receipt = completed(row.result, items[row.scope])
            verify(receipt not in receipts, "Distinct purchase keys returned the same reservation")
            receipts[receipt] = (items[row.scope], row.quantity)
            balances[row.scope] -= row.quantity
        else:
            denied(row.result, 409, FENCED)
            rejected += 1
    overlap = sum(row.started < acknowledged and row.finished > started for row in attempts)
    after = sum(row.started >= acknowledged for row in attempts)
    verify(len(attempts) == CLIENTS * REQUESTS and len(receipts) + rejected == len(attempts)
           and min(len(receipts), rejected, overlap, after) > 0, "Race did not exercise both sides of the fence")
    read_report = {}
    for label, calls in reads.items():
        post = [units for begin, _, units in calls if begin >= acknowledged]
        verify(calls[0][1] <= started and post, "Read coverage missed one side of the fence transition")
        during = sum(begin <= acknowledged and end >= started for begin, end, _ in calls)
        read_report[label] = {"http_200": len(calls), "overlapping_acquisition": during,
                              "started_after_ack": len(post), "latency_ms": latency_ms(calls)}
        if label in balances:
            verify(all(units == balances[label] for units in post),
                   "A seller read started after acknowledgement saw a changing balance")
    return active, receipts, balances, {
        "clients": CLIENTS, "replicas": len(origins), "requests_sent": len(attempts),
        "http_200": len(receipts), "http_409_fenced": rejected,
        "calls_overlapping_fence_request": overlap, "started_after_fence_ack": after, "reads": read_report,
        "fence_ack_latency_ms": round((acknowledged - started) * 1000, 3)}


def exporter(base, project_id, source_file, out, *options):
    return [sys.executable, "-B", ROOT / "sdk/standalone/export_inventory.py", "--url", base, "--project-id",
            project_id, "--workflow", WORKFLOW, "--sources-file", source_file, "--out", out, *options]


def run_export(base, project_id, key, source_file, out, *options):
    command = exporter(base, project_id, source_file, out, *options)
    subprocess.run(command, env={**clean_env(), "NEXUS_PROJECT_KEY": key}, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, check=True, timeout=40)


def pause_export(base, project_id, key, source_file, active, out, while_blocked, *, kill):
    """Pause the second scoped read at a loopback relay, either side of the upstream response."""
    path = "/v1/projects/" + project_id + "/catalog/books/snapshot"
    pair = {"generation": active["generation"], "fence_id": active["fence_id"]}
    expected_query = {"fence_generation": [str(active["generation"])], "fence_id": [active["fence_id"]]}
    paused, finish = threading.Event(), threading.Event()
    snapshots = []
    errors = []

    class Relay(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            request = urlsplit(self.path)
            scoped = request.path == path
            if scoped and parse_qs(request.query, keep_blank_values=True) != expected_query:
                errors.append("Exporter omitted or changed the source fence identity in a scoped read")
            # For the branch-change drill the second snapshot must execute on the new branch.
            if scoped and len(snapshots) == 1 and not kill:
                paused.set()
                finish.wait(12)
            with closing(http.client.HTTPConnection(*local_address(base), timeout=8)) as upstream:
                upstream.request("GET", self.path, headers={"Authorization": self.headers["Authorization"]})
                response = upstream.getresponse()
                payload = response.read()
                if scoped:
                    snapshots.append(response.status)
                    if response.status == 200 and json.loads(payload).get("write_fence") != pair:
                        errors.append("Captured source snapshot did not confirm the requested fence")
                    if len(snapshots) == 2 and kill:
                        paused.set()
                        finish.wait(12)
                        return
                self.send_response(response.status)
                self.send_header("Content-Type", response.getheader("Content-Type", "application/json"))
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

    with HTTPServer(("127.0.0.1", 0), Relay) as relay:
        serve = threading.Thread(target=relay.serve_forever)
        serve.start()
        try:
            cmd = exporter(f"http://127.0.0.1:{relay.server_port}", project_id, source_file, out,
                           "--fence-generation", str(active["generation"]), "--fence-id", active["fence_id"])
            with subprocess.Popen(cmd, env={**clean_env(), "NEXUS_PROJECT_KEY": key}, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
                try:
                    verify(paused.wait(10), "Exporter did not request both scoped snapshots")
                    while_blocked()
                    if kill:
                        proc.kill()
                    finish.set()
                    result = proc.wait(timeout=12)
                    verify(result == (-signal.SIGKILL if kill else 1) and not os.path.lexists(out),
                           "Interrupted or mixed-branch exporter unexpectedly published a release")
                finally:
                    finish.set()
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
        finally:
            finish.set()
            relay.shutdown()
            serve.join(5)
    verify(not errors and snapshots == [200, 200 if kill else 409],
           "Unexpected source snapshot identity or status during suspended capture")
    return snapshots


def check_db(path, items, balances, records):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        verify(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)] and
               db.execute("PRAGMA foreign_key_check").fetchall() == [], "SQLite integrity check failed")
        actual = db.execute("SELECT scope,id,units FROM inventory").fetchall()
        verify(set(actual) == {(scope, items[scope], amount) for scope, amount in balances.items()},
               "SQLite inventory differs from the last acknowledged native balances")
        saved = db.execute("SELECT id,item_id,quantity,principal,scope FROM reservations").fetchall()
        receipts = db.execute("SELECT reservation_id,item_id,quantity,principal,scope FROM receipts").fetchall()
        verify(saved == receipts == records, "Unexpected reservation or durable receipt")


def verify_automatic_acquisition(base, neighbor, work):
    with closing(Api(base, neighbor.editor.token)) as other:
        # First prove the second project can write while the first is fenced.
        row = other.call("POST", neighbor.data("books"), {"available": 9, "shop": "east"})
        schema = other.call("POST", neighbor.path + "/freeze", {})
        sources = work / "neighbor-sources.json"
        export = work / "neighbor-capture"
        grants = {s: other.call("POST", neighbor.path + "/keys", {"role": "role:" + s})["key"] for s in OPENING}
        private_json(sources, grants)
        project_id = neighbor.path.rsplit("/", 1)[1]
        run_export(base, project_id, other.token, sources, export, "--acquire-fence")
        active = other.call("GET", neighbor.path + "/write-fence")
        capture = json.loads((export / "handoff.json").read_bytes())
        verify(active["active"] is True and active["generation"] == capture["generation"] == 1
               and active["fence_id"] == capture["fence_id"] and re.fullmatch(r"[0-9a-f]{32}", active["fence_id"])
               and capture["project_id"] == project_id and capture["definition_digest"] == schema["digest"],
               "Automatic capture was published without the neighbor's active fence")
        check_db(export / "seed.sqlite", {"east": row["id"]}, {"east": 9}, [])
        denied(json_request(other, "PATCH", neighbor.data("books", row["id"]), {"available": 11}), 409, FENCED)
        fence_path = neighbor.path + "/write-fence"
        revision = {"definition_version": schema["version"], "definition_digest": schema["digest"]}
        def change_source_branch():
            released = other.call("PUT", fence_path, {**revision, "expected_generation": active["generation"],
                                   "fence_id": active["fence_id"], "active": False})
            verify(released["generation"] == 2 and released["active"] is False and released["fence_id"] == "",
                   "Explicit release did not clear the acquisition")
            fresh = other.call("PATCH", neighbor.data("books", row["id"]), {"available": 11})
            verify(fresh["available"] == 11, "Explicit release did not restore neighbor writes")
            next_fence = other.call("PUT", fence_path, {**revision, "expected_generation": 2, "active": True})
            verify(next_fence["generation"] == 3 and next_fence["fence_id"] != active["fence_id"],
                   "Source branch did not change after release and reacquisition")

        statuses = pause_export(base, project_id, other.token, sources, active, work / "mixed",
                                change_source_branch, kill=False)
        verify(other.call("GET", fence_path)["generation"] == 3 and not (work / "mixed").exists(),
               "Failed capture reopened or published the wrong source branch")
        return active["fence_id"], statuses


def native(args, work, bundle):
    with private_database_core(args.core) as fixture, ExitStack() as clients:
        first = fixture.base
        peer, peer_process = fixture.start_replica()
        project = Project(first, fixture.admin, "handoff-bookstore")
        neighbor = Project(peer, fixture.admin, "handoff-neighbor")
        for p in (project, neighbor):
            clients.callback(p.editor.close)
            clients.callback(p.deploy.close)
            p.provision(json.loads(SPEC.read_bytes()))
        key = project.editor.token
        active_path, route = project.path + "/write-fence", project.path + "/operations/" + WORKFLOW
        project_id = project.path.rsplit("/", 1)[1]
        schema = project.editor.call("GET", project.path + "/schema")
        transition = {"active": True, "expected_generation": 0, "definition_version": schema["version"],
                      "definition_digest": schema["digest"]}
        inactive = project.editor.call("GET", active_path)
        verify(inactive["active"] is False and inactive["generation"] == 0 and inactive["fence_id"] == "", "New tenant has a pre-existing fence")
        denied(json_request(project.editor, "PUT", active_path, transition), 409, "project_not_frozen")
        project.editor.call("POST", project.path + "/freeze", {})
        scoped = {s: clients.enter_context(closing(project.issue("role:" + s))).token for s in OPENING}
        operation = clients.enter_context(closing(project.issue("operation:" + WORKFLOW))).token
        reader = clients.enter_context(closing(project.issue("reader"))).token
        for token in (None, fixture.admin, project.deploy.token, neighbor.editor.token, scoped["east"], operation, reader):
            with closing(Api(peer, token)) as client:
                for method in ("GET", "PUT"):
                    denied(json_request(client, method, active_path, transition if method == "PUT" else None),
                           403, "forbidden")
        title = "uncaptured " + secrets.token_hex(8)
        items = {s: project.editor.call("POST", project.data("books"), {"shop": s, "available": opening,
                                                                        "title": title})["id"]
                 for s, opening in OPENING.items()}
        lost_key = str(uuid4())
        lost = drop_committed_response(peer, operation, route, {"book": items["east"], "qty": 3}, lost_key)
        lost_id = completed((200, lost), items["east"])
        after_lost = OPENING.copy()
        after_lost["east"] -= 3
        active, receipts, balances, traffic = reserve_during_fence((first, peer), project.path, operation, scoped,
                                                                   items, after_lost, project.editor, transition)
        fence_id = active["fence_id"]
        verify(re.fullmatch(r"[0-9a-f]{32}", fence_id) and
               active == {"generation": 1, "fence_id": fence_id, "active": True, "definition_digest": schema["digest"],
                          "definition_version": schema["version"]}, "Fence did not bind its source definition")
        verify(lost_id not in receipts, "Lost response and new customer purchase had the same receipt")
        receipts[lost_id] = (items["east"], 3)
        with closing(Api(peer, key)) as editor:
            verify(editor.call("GET", active_path) == active, "Peer did not observe the acknowledged fence")
            for method, path, body in (("POST", project.data("books"), {"shop": "east", "available": 4}),
                                      ("PATCH", project.data("books", items["west"]), {"available": 77}),
                                      ("DELETE", project.data("books", items["west"]), None),
                                      ("POST", project.path + "/batch", {"operations": [{"method": "PATCH",
                                       "resource": "books", "id": items["east"], "body": {"available": 0}}]})):
                denied(json_request(editor, method, path, body), 409, FENCED)
        source_file = work / "sources.json"
        private_json(source_file, scoped)
        def try_new_purchases():
            # The first grant already supplied its snapshot. The exporter is awaiting the second.
            for origin, scope in ((first, "east"), (peer, "west")):
                denied(execute(origin, route, operation, items[scope], 2, str(uuid4())), 409, FENCED)

        snapshots = pause_export(peer, project_id, key, source_file, active, work / "interrupted",
                                 try_new_purchases, kill=True)
        for process in (fixture.process, peer_process):
            process.kill()
            process.wait(timeout=5)
        restarted, _ = fixture.start_replica()
        with closing(Api(restarted, key)) as editor:
            verify(editor.call("GET", "/healthz")["status"] == "ok" and editor.call("GET", active_path) == active,
                   "Source restart failed to preserve the acknowledged fence")
            denied(json_request(editor, "PUT", active_path, {**transition, "active": False, "fence_id": fence_id}),
                   409, "fence_conflict")
            denied(execute(restarted, route, operation, items["east"], 1, str(uuid4())), 409, FENCED)
            verify(execute(restarted, route, operation, items["east"], 3, lost_key) == (200, lost),
                   "Uncertain source purchase did not recover its receipt behind the fence")
            rows = editor.call("GET", project.data("reservations", limit=200))
            verify({row["id"]: (row["book_id"], row["quantity"]) for row in rows} == receipts,
                   "Native ledger differs from the committed purchases after restart")
            for scope, amount in balances.items():
                with closing(Api(restarted, scoped[scope])) as seller:
                    verify(seller.call("GET", project.data("books")) == [{"id": items[scope], "available": amount}],
                           "Fenced seller read returned incorrect fields, items or stock")
            other_acquisition, mixed_snapshots = verify_automatic_acquisition(restarted, neighbor, work)
            verify(other_acquisition != fence_id, "Two tenant acquisitions received the same fence identity")
            run_export(restarted, project_id, key, source_file, bundle, "--fence-generation", str(active["generation"]),
                       "--fence-id", fence_id)
            verify(editor.call("GET", active_path) == active, "Exporter reopened the source")
        manifest = json.loads((bundle / "manifest.json").read_bytes())
        handoff = json.loads((bundle / "handoff.json").read_bytes())
        seed_sha = hashlib.sha256((bundle / "seed.sqlite").read_bytes()).hexdigest()
        verify(handoff == {"format": "nexuscore.inventory-handoff.v1", "generation": active["generation"], "fence_id": fence_id,
                           "project_id": project_id, "definition_version": schema["version"],
                           "definition_digest": schema["digest"], "dataset_id": manifest["dataset_id"],
                           "seed_sha256": seed_sha} and seed_sha == manifest["seed_sha256"],
               "Capture receipt did not bind the checked seed, generation and definition")
        with closing(sqlite3.connect((bundle / "seed.sqlite").resolve().as_uri() + "?mode=ro", uri=True)) as db:
            verify(db.execute("SELECT dataset_id FROM meta").fetchall() == [(handoff["dataset_id"],)],
                   "Captured seed did not identify the recorded dataset")
        files = inspect_bundle(bundle, [key, project.deploy.token, title, fixture.admin, *scoped.values(), operation,
                                        neighbor.editor.token], entrypoint="public/index.php")
        check_db(bundle / "seed.sqlite", items, balances, [])
        out = {"race": traffic, "generation": active["generation"], "source_starting_units": OPENING,
               "source_debited_units": {s: OPENING[s] - n for s, n in balances.items()}, "source_final_and_seed_units": balances,
               "source_reservations": len(receipts), "lost_source_response_replayed_after_restart": True,
               "both_source_processes_killed": True, "restarted_fence_and_health_checked": True,
               "source_write_still_refused_after_restart": True, "stale_release_http": 409,
               "roles_refused_read_and_control": ["anonymous", "instance admin", "deploy", "foreign editor",
                                                  "scoped seller", "operation", "reader"],
               "reads_while_fenced": ["both scoped sellers", "reservations", "health", "fence status"],
               "guarded_native_writes": ["insert", "update", "delete", "batch", "workflow"],
               "neighbor_write_http_ok": True, "interrupted_export_observed_snapshots": len(snapshots),
               "interrupted_capture_scoped_snapshot_http": snapshots, "changed_branch_scoped_snapshot_http": mixed_snapshots,
               "fresh_purchases_denied_while_capture_in_progress": 2,
               "neighbor_automatic_acquisition_and_independent_release": True,
               "interrupted_destination_absent": True, "capture_receipt": handoff,
               "generated_files_sha256": files}
    for origin in (first, peer, restarted):
        with socket.socket() as probe:
            probe.settimeout(1)
            verify(probe.connect_ex(local_address(origin)) != 0, "Source listener is still available")
    verify(not subprocess.check_output([*local_docker(), "ps", "--all", "--quiet", "--filter",
                                        "id=" + fixture.container], timeout=12).strip(), "Source database not removed")
    return out, items, route


def run(args):
    if os.geteuid() == 0 or (args.example_out and os.path.lexists(args.example_out)):
        raise ValueError("Run as an unprivileged user and choose a new release directory")
    with tempfile.TemporaryDirectory(prefix="nx-handoff-") as temporary:
        work = Path(temporary)
        bundle, app = work / "export", work / "app"
        report, items, route = native(args, work, bundle)
        shutil.copytree(bundle, app)
        framework = install_laravel(args.php, args.composer, app, work / "composer", inventory=True)
        private = work / "state"
        private.mkdir(mode=0o700)
        state, config = private / "ledger.sqlite", private / "grants.json"
        token = secrets.token_urlsafe(32)
        private_json(config, {"buyer": {"token": token, "scope": "east"}})
        init(args.php, app, state)
        balances = report["source_final_and_seed_units"].copy()
        check_db(state, items, balances, [])
        with fpm_catalog_app(args.fpm, args.nginx, app, config, work / "gateway", inventory_db=state) as gateway:
            result = execute(gateway.base, route, token, items["east"], 2, "first-target-purchase")
            receipt = completed(result, items["east"])
            verify(execute(gateway.base, route, token, items["east"], 2, "first-target-purchase") == result,
                   "Independent Laravel replay changed the first purchase")
            denied(execute(gateway.base, route, token, items["west"], 1, "foreign-book"), 409, "condition_failed")
        balances["east"] -= 2
        check_db(state, items, balances, [(receipt, items["east"], 2, "buyer", "east")])
        check_db(bundle / "seed.sqlite", items, report["source_final_and_seed_units"], [])
        if args.example_out:
            publish_example(bundle, args.example_out)
    return {"status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
            "core_sha256": hashlib.sha256(Path(args.core).read_bytes()).hexdigest(), **report,
            "source_database_removed_before_laravel": True, "framework": framework,
            "laravel_purchase_and_replay": [200, 200], "cross_seller_target_http": 409,
            "independent_final_units": balances, "new_laravel_reservations_and_receipts": 1}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "php", "composer", "fpm", "nginx"):
        cli.add_argument("--" + name, type=executable, required=True)
    cli.add_argument("--example-out", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = json.dumps(run(args), indent=2) + "\n"
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
