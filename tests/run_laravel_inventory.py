#!/usr/bin/env python3
"""Export a scoped workflow, stop NexusCore, and reserve the final book on two real Laravel workers."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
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
from uuid import UUID, uuid4

from local_client import Api, Project, local_address
from lost_response import drop_committed_response
from php_catalog_fixture import install_laravel, php_version
from releases import verify
from restart import stop
from run_database_recovery import executable, interrupt, private_database_core
from run_php_fpm_catalog import fpm_catalog_app, wait_for
from run_queue_recovery import local_docker
from run_standalone_catalog import private_json
from run_standalone_flask import clean_env, inspect_bundle
from run_standalone_php_catalog import publish_example


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = "reserve_book"
EAST, WEST = "east", "west"
INVENTORY = {"final": (EAST, 1), "bulk": (EAST, 4), "empty": (EAST, 0), "west": (WEST, 2)}
SPEC = ROOT / "sdk/standalone/examples/inventory-reservation.json"


def execute(base, route, token, item, amount, key):
    with closing(Api(base, token)) as client:
        status, raw = client.raw("POST", route, {"book": item, "qty": amount},
                                 {"Idempotency-Key": key} if key is not None else {})
    return status, json.loads(raw)


def completed(result, item):
    status, body = result
    verify(status == 200 and set(body) == {"steps"} and set(body["steps"]) == {"take_stock", "record"},
           f"Unexpected reservation response (HTTP {status})")
    steps = body["steps"]
    verify(steps["take_stock"] == item and str(UUID(steps["record"])) == steps["record"],
           "Reservation returned incorrect step IDs")
    return steps["record"]


def denied(result, status, code):
    actual, body = result
    verify(actual == status and set(body) == {"error"} and body["error"].get("code") == code,
           f"Expected {status} {code}, got {actual} {body.get('error', {}).get('code')}")


def race(base, route, tokens, item, key, *, writer=None):
    ready = threading.Barrier(len(tokens) + 1)

    def post(token):
        ready.wait(timeout=8)
        return execute(base, route, token, item, 1, key)

    with ThreadPoolExecutor(max_workers=len(tokens)) as pool:
        calls = [pool.submit(post, token) for token in tokens]
        ready.wait(timeout=8)
        if writer is not None:
            # Allow both real workers to enter SQLite while the local observer holds the write lock.
            time.sleep(0.18)
            writer.rollback()
        return [call.result(timeout=12) for call in calls]


def one_winner(results, item):
    verify(sorted(s for s, _ in results) == [200, 409], "Final item did not have exactly one winner")
    winner = next(i for i, (s, _) in enumerate(results) if s == 200)
    completed(results[winner], item)
    denied(results[1 - winner], 409, "condition_failed")
    return winner


def export(base, project_id, token, sources, out, *, accepted=True, workflow=WORKFLOW):
    env = {**clean_env(), "NEXUS_PROJECT_KEY": token}
    result = subprocess.run([sys.executable, "-B", ROOT / "sdk/standalone/export_inventory.py",
                             "--url", base, "--project-id", project_id, "--workflow", workflow,
                             "--sources-file", sources, "--out", out], env=env,
                            capture_output=True, timeout=50, stdin=subprocess.DEVNULL)
    verify((result.returncode == 0) == accepted and out.is_dir() == accepted,
           "Inventory export returned an unexpected result")


def native_fixture(core, out, work):
    with private_database_core(core) as source, ExitStack() as clients:
        project = Project(source.base, source.admin, "inventory-export")
        clients.callback(project.editor.close)
        clients.callback(project.deploy.close)
        version = project.provision(json.loads(SPEC.read_bytes()))
        grants = {s: clients.enter_context(closing(project.issue("role:" + s))).token for s in (EAST, WEST)}
        sources = work / "sources.json"
        private_json(sources, grants)
        project_id = project.path.rsplit("/", 1)[1]
        export(source.base, project_id, project.editor.token, sources, work / "development", accepted=False)
        project.editor.call("POST", project.path + "/freeze", {})
        hidden_title = "private title " + secrets.token_hex(12)
        items = {name: project.editor.call("POST", project.data("books"), {"shop": shop, "available": opening,
                                                                           "title": hidden_title})["id"]
                 for name, (shop, opening) in INVENTORY.items()}
        export(source.base, project_id, project.deploy.token, sources, work / "deploy", accepted=False)
        overlapping = work / "overlap-sources.json"
        private_json(overlapping, {EAST: grants[EAST], WEST: grants[EAST]})
        export(source.base, project_id, project.editor.token, overlapping, work / "overlap", accepted=False)
        export(source.base, project_id, project.editor.token, sources, out)
        route = project.path + "/operations/" + WORKFLOW
        ops = [clients.enter_context(closing(project.issue("operation:" + WORKFLOW))).token for _ in range(2)]
        key = str(uuid4())
        result = race(source.base, route, ops, items["final"], key)
        winner = one_winner(result, items["final"])
        verify(execute(source.base, route, ops[winner], items["final"], 1, key) == result[winner],
               "Native operation replay changed its receipt")
        denied(execute(source.base, route, grants[EAST], items["bulk"], 1, str(uuid4())), 403, "forbidden")
        rows = project.editor.call("GET", project.data("reservations"))
        verify(len(rows) == 1 and rows[0]["id"] == result[winner][1]["steps"]["record"]
               and rows[0]["book_id"] == items["final"] and rows[0]["quantity"] == 1
               and project.editor.call("GET", project.data("books", items["final"]))["available"] == 0,
               "Native mutation or receipt did not match the operation")
        excluded = [project.editor.token, project.deploy.token, source.admin, hidden_title, *grants.values(), *ops]
        files = inspect_bundle(out, excluded, entrypoint="public/index.php")
        sources.unlink()
        overlapping.unlink()
    verify(source.process.poll() is not None, "Source API still running")
    with socket.socket() as check:
        check.settimeout(1)
        verify(check.connect_ex(local_address(source.base)) != 0, "Source listener still accepts connections")
    verify(not subprocess.check_output([*local_docker(), "ps", "--all", "--quiet", "--filter",
                                        "id=" + source.container], timeout=15).strip(), "Source database still running")
    return items, route, files, version, grants[EAST]


def init(php, app, state, *, accepted=True):
    result = subprocess.run([php, "bin/init-inventory.php"], cwd=app,
                            env={**clean_env(), "NEXUS_INVENTORY_DB": str(state)}, capture_output=True, timeout=15)
    verify((result.returncode == 0) == accepted, "Unexpected database initialization result")


def check_store(state, items, balances, reservations):
    with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)) as db:
        verify(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)] and
               db.execute("PRAGMA foreign_key_check").fetchall() == [], "Runtime SQLite constraints failed")
        actual = db.execute("SELECT id, scope, units FROM inventory").fetchall()
        verify(set(actual) == {(items[n], INVENTORY[n][0], units) for n, units in balances.items()},
               "Inventory contents differ from independently expected balances")
        saved = db.execute("SELECT id, principal, scope, item_id, quantity FROM reservations").fetchall()
        receipts = db.execute("SELECT reservation_id, principal, scope, item_id, quantity FROM receipts").fetchall()
        verify(sorted(saved) == sorted(receipts) == sorted(reservations), "Unexpected reservation or receipt")


def replace_grants(path, grants):
    temp = path.with_suffix(".new")
    private_json(temp, grants)
    os.replace(temp, path)


def detached(args, app, items, route, old_source_key, work):
    installation = install_laravel(args.php, args.composer, app, work / "composer", inventory=True)
    state_dir = work / "private"
    state_dir.mkdir(mode=0o700)
    state = state_dir / "state.sqlite"
    init(args.php, app, state)
    verify(state.stat().st_mode & 0o077 == 0, "Runtime DB must be private")
    balances = {n: units for n, (_, units) in INVENTORY.items()}
    check_store(state, items, balances, [])
    aliases = ("alice", "bob", "carol")
    grants = {a: {"token": secrets.token_urlsafe(32), "scope": WEST if a == "carol" else EAST} for a in aliases}
    config = state_dir / "grants.json"
    private_json(config, grants)
    rows = []
    with fpm_catalog_app(args.fpm, args.nginx, app, config, work / "gateway", inventory_db=state) as gateway:
        origin = gateway.base
        a, b, c = [grants[alias]["token"] for alias in aliases]
        denied(execute(origin, route, None, items["final"], 1, "missing"), 401, "unauthorized")
        denied(execute(origin, route, old_source_key, items["bulk"], 1, "foreign"), 403, "forbidden")
        denied(execute(origin, route, a, items["final"], 1, None), 400, "invalid_input")
        denied(execute(origin, route, a, items["final"], 0, "bad-quantity"), 400, "invalid_input")
        denied(execute(origin, route, a, items["west"], 1, "wrong-shop"), 409, "condition_failed")
        denied(execute(origin, route, c, items["empty"], 1, "wrong-shop"), 409, "condition_failed")
        with closing(Api(origin, a)) as client:
            client.call("GET", route, expect=(405,))
            for path in ("/seed.sqlite", "/manifest.json", "/bin/init-inventory.php", "/bin/migrate-inventory.py",
                         "/bin/ledger_backup.py", "/bin/inventory-schema-v1.sql", "/vendor/autoload.php"):
                client.call("GET", path, expect=(404,))
        check_store(state, items, balances, [])
        log = gateway.run_dir / "fpm-access.log"
        offset = log.stat().st_size
        workers = gateway.workers()
        with closing(sqlite3.connect(state)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            results = race(origin, route, (a, b), items["final"], "last-copy", writer=writer)
        winner = one_winner(results, items["final"])
        winner_alias = aliases[winner]
        success = results[winner]
        rows.append((success[1]["steps"]["record"], winner_alias, EAST, items["final"], 1))
        balances["final"] = 0

        def served_by_both():
            with log.open("rb") as stream:
                stream.seek(offset)
                served = {int(line.split()[0]) for line in stream if line.strip().split()[1:] in ([b"200"], [b"409"])}
            return served == workers

        wait_for(served_by_both, "Both FPM workers must handle the synchronized two-buyer race")
        check_store(state, items, balances, rows)
        for index, (alias, token) in enumerate(zip(aliases[:2], (a, b)), start=1):
            result = execute(origin, route, token, items["bulk"], index, "shared-business-key")
            reservation = completed(result, items["bulk"])
            rows.append((reservation, alias, EAST, items["bulk"], index))
            balances["bulk"] -= index
        denied(execute(origin, route, a, items["bulk"], 2, "shared-business-key"), 409, "idempotency_conflict")
        duplicates = race(origin, route, [a] * 6, items["bulk"], "retry-together")
        reservation = completed(duplicates[0], items["bulk"])
        verify(all(r == duplicates[0] for r in duplicates), "Concurrent identical retries diverged")
        rows.append((reservation, "alice", EAST, items["bulk"], 1))
        balances["bulk"] -= 1
        check_store(state, items, balances, rows)
        old = grants[winner_alias]["token"]
        replacement = secrets.token_urlsafe(32)
        grants[winner_alias] = {"scope": EAST, "token": replacement}
        replace_grants(config, grants)
        denied(execute(origin, route, old, items["final"], 1, "last-copy"), 403, "forbidden")
        verify(execute(origin, route, replacement, items["final"], 1, "last-copy") == success,
               "Rotating a principal key lost its committed receipt")
        grants[winner_alias]["scope"] = WEST
        replace_grants(config, grants)
        denied(execute(origin, route, replacement, items["final"], 1, "last-copy"), 409, "idempotency_conflict")
        grants[winner_alias]["scope"] = EAST
        replace_grants(config, grants)
        lost = drop_committed_response(origin, c, route, {"book": items["west"], "qty": 1}, "last-copy")
        rows.append((completed((200, lost), items["west"]), "carol", WEST, items["west"], 1))
        balances["west"] -= 1
        check_store(state, items, balances, rows)
        stop(gateway.master)
        init(args.php, app, state, accepted=False)
        gateway.start_master()
        verify(execute(origin, route, replacement, items["final"], 1, "last-copy") == success,
               "Restart did not replay the committed reservation")
        west_result = execute(origin, route, c, items["west"], 1, "last-copy")
        verify(west_result == (200, lost), "Buyer did not recover the committed result lost before restart")

        # An unknown future ledger format must refuse even a previously accepted purchase.
        with closing(sqlite3.connect(state)) as db:
            db.execute("PRAGMA user_version=3")
            with closing(Api(origin)) as health:
                response = health.call("GET", "/healthz", expect=(503,))
                verify(response["error"]["code"] == "inventory_unavailable", "Unexpected layout health response")
            for key in ("last-copy", "new-sale-on-unknown-layout"):
                denied(execute(origin, route, c, items["west"], 1, key), 503, "inventory_unavailable")
            check_store(state, items, balances, rows)
            db.execute("PRAGMA user_version=0")
        verify(execute(origin, route, c, items["west"], 1, "last-copy") == west_result,
               "Unknown layout check changed the prior receipt")
        check_store(state, items, balances, rows)
    return {"framework": installation, "final_item_race_http": [200, 409], "concurrent_workers_observed": 2,
            "concurrent_retries": len(duplicates), "same_retry_result": True, "new_key_recovered_same_receipt": True,
            "lost_reply_original_receipt_recovered_after_restart": True, "new_scope_refused_old_receipt_http": 409, "reread_after_fpm_restart": True,
            "cross_scope_undisclosed_http": 409, "source_credential_refused_http": 403,
            "reinitialization_refused": True, "balances": balances, "reservations": len(rows),
            "matching_persistent_receipts": len(rows), "sqlite_integrity": "ok",
            "unknown_ledger_layout_http": {"health": 503, "write": 503, "replay": 503}}


def run(args):
    if os.geteuid() == 0:
        raise ValueError("Run the private PHP-FPM pool as an unprivileged Linux user")
    if args.example_out and os.path.lexists(args.example_out):
        raise ValueError("Choose a new example directory")
    with tempfile.TemporaryDirectory(prefix="nx-inventory-") as temporary:
        work = Path(temporary)
        bundle = work / "export"
        items, route, files, version, source_key = native_fixture(args.core, bundle, work)
        app = work / "installed"
        shutil.copytree(bundle, app)
        result = detached(args, app, items, route, source_key, work)
        verify(files == inspect_bundle(bundle, [source_key], entrypoint="public/index.php"),
               "Serving the independent release changed its export")
        if args.example_out:
            publish_example(bundle, args.example_out)
    return {"status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
            "core_sha256": hashlib.sha256(Path(args.core).read_bytes()).hexdigest(), "php_runtime": php_version(args.php),
            "definition_version": version, "seeded_scopes": [EAST, WEST], "source_database_removed": True,
            "native_final_item_race_http": [200, 409], "native_success_replayed": True,
            "refused_exports": ["development", "deploy role", "overlapping scoped items"],
            "detached": result, "generated_files_sha256": files}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "php", "composer", "fpm", "nginx"):
        cli.add_argument("--" + name, type=executable, required=True)
    cli.add_argument("--example-out", type=Path, help="publish the checked example in a new directory")
    cli.add_argument("--output", type=Path)
    options = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = json.dumps(run(options), indent=2) + "\n"
    if options.output:
        options.output.write_text(report, encoding="utf-8")
    print(report, end="")
