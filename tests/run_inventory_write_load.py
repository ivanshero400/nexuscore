#!/usr/bin/env python3
"""Measure new authenticated Laravel reservations and reconcile every committed sale to a checkout response."""

import argparse
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
from uuid import UUID

from load import host_limits
from local_client import Project, local_address
from php_catalog_fixture import install_laravel, php_version
from releases import verify
from restart import stop
from run_database_recovery import executable, interrupt, private_database_core
from run_laravel_inventory import EAST, WEST, SPEC, WORKFLOW, completed, execute, export, init
from run_php_fpm_catalog import fpm_catalog_app
from run_php_fpm_load import artisan_caches, fpm_options, group_usage
from run_queue_recovery import local_docker
from run_standalone_catalog import private_json
from run_standalone_catalog_load import CLIENTS, QUEUE_CAPACITY, RATES, measure_arrivals, metadata_ok
from run_worker_recovery import direct_children


SCOPES = (EAST, WEST)
OPENING_UNITS = 20000


def seed(core, app, work):
    with private_database_core(core) as source, ExitStack() as clients:
        project = Project(source.base, source.admin, "standalone-sale-load")
        clients.callback(project.editor.close)
        clients.callback(project.deploy.close)
        version = project.provision(json.loads(SPEC.read_bytes()))
        project.editor.call("POST", project.path + "/freeze", {})
        items = {s: project.editor.call("POST", project.data("books"),
                                        {"shop": s, "title": s + " edition", "available": OPENING_UNITS})["id"]
                 for s in SCOPES}
        config = work / "source-grants.json"
        private_json(config, {s: clients.enter_context(closing(project.issue("role:" + s))).token for s in SCOPES})
        export(source.base, project.path.rsplit("/", 1)[1], project.editor.token, config, app)
        config.unlink()
    verify(source.process.poll() is not None, "Source process remained alive")
    with socket.socket() as check:
        check.settimeout(1)
        verify(check.connect_ex(local_address(source.base)) != 0, "Source still accepts HTTP requests")
    verify(not subprocess.check_output([*local_docker(), "ps", "--all", "--quiet", "--filter",
                                        "id=" + source.container], timeout=15).strip(), "Source database remained active")
    return project.path + "/operations/" + WORKFLOW, items, str(version)


def reconcile(dbfile, items, expected, *, immutable=False):
    with closing(sqlite3.connect(dbfile.as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro"), uri=True)) as db:
        verify(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)] and
               not db.execute("PRAGMA foreign_key_check").fetchall(), "Reservation database integrity check failed")
        reservations = db.execute("SELECT id, principal, scope, item_id, quantity FROM reservations").fetchall()
        version = db.execute("PRAGMA user_version").fetchone()[0]
        verify(version in (0, 2), "Unexpected ledger version")
        receipts_table = "receipts" if version == 0 else "inventory_receipts_v2"
        receipts = db.execute("SELECT idempotency_key, reservation_id, principal, scope, item_id, quantity FROM "
                              + receipts_table).fetchall()
        verify(len(reservations) == len(receipts) == len(expected)
               and set(reservations) == set(expected.values())
               and {row[0]: row[1:] for row in receipts} == expected,
               "Committed reservation, principal, request key or receipt differs from checked HTTP responses")
        units = {scope: sum(row[4] for row in reservations if row[2] == scope) for scope in SCOPES}
        stocks = {scope: OPENING_UNITS - units[scope] for scope in SCOPES}
        verify(set(db.execute("SELECT id, scope, units FROM inventory")) ==
               {(items[scope], scope, remaining) for scope, remaining in stocks.items()} and min(stocks.values()) >= 0,
               "Ledger quantities and persisted inventory balances differ")
    return {"reservations": len(reservations), "matching_receipts": len(receipts), "consumed_units_by_scope": units,
            "remaining_units_by_scope": stocks, "sqlite_integrity": "ok"}


def measure_writes(gateway, state, route, items, grants, version, seconds, *, expected=None, key_prefix="sale"):
    fpm_workers = gateway.workers()
    nginx_workers = direct_children(gateway.nginx)
    verify(len(fpm_workers) == 2 and len(nginx_workers) == 1, "Expected exactly two FPM workers and one Nginx worker")
    pids = (gateway.master.pid, gateway.nginx.pid, *fpm_workers, *nginx_workers)
    headers = {s: {"Authorization": "Bearer " + grants[s + "_buyer"]["token"]} for s in SCOPES}
    stages = []
    if expected is None:
        expected = {}
    previous_count = len(expected)
    lock = threading.Lock()

    def warm(api):
        verify(api.call("GET", "/healthz") == {"status": "ok"}, "Fresh worker is not ready")

    for stage, rate in enumerate(RATES, 1):
        def purchase(api, scope, sequence):
            key = f"{key_prefix}-{stage}-{sequence}"
            units = 1 + (sequence // len(SCOPES)) % 2
            status, raw, reply = api.raw_with_headers("POST", route, {"book": items[scope], "qty": units},
                                                      {**headers[scope], "Idempotency-Key": key})
            if status != 200:
                return f"http_{status}"
            if not metadata_ok(reply, version):
                return "response_metadata_mismatch"
            try:
                rid = completed((status, json.loads(raw)), items[scope])
                if UUID(rid).version != 4:
                    return "reservation_id_mismatch"
            except (AssertionError, KeyError, TypeError, ValueError):
                return "response_content_mismatch"
            with lock:
                expected[key] = (rid, scope + "_buyer", scope, items[scope], units)
            return "valid"

        result = measure_arrivals(gateway.base, pids, rate, seconds, SCOPES, warm, purchase, sample_usage=group_usage)
        result["ledger_after_stage"] = reconcile(state, items, expected)
        stages.append(result)
        verify(gateway.workers() == fpm_workers and direct_children(gateway.nginx) == nginx_workers,
               "Gateway worker changed during the timed write stages")
    total = sum(s["valid_responses"] for s in stages)
    verify(total == len(expected) - previous_count and total > 0, "Write validation did not retain every unique client request")
    before = reconcile(state, items, expected)
    key, (rid, alias, scope, item, units) = next(iter(expected.items()))
    stop(gateway.master)
    gateway.start_master()
    result = execute(gateway.base, route, grants[alias]["token"], item, units, key)
    verify(completed(result, item) == rid and reconcile(state, items, expected) == before,
           "Replay after a master restart changed the receipt or inventory")
    return stages, before


def run(args):
    if os.geteuid() == 0:
        raise ValueError("Run the disposable FPM pool as an unprivileged Linux account")
    if os.environ.get("COMPOSER_DISABLE_NETWORK") != "1" or not os.environ.get("COMPOSER_CACHE_DIR"):
        raise ValueError("Supply a populated private COMPOSER_CACHE_DIR and set COMPOSER_DISABLE_NETWORK=1")
    fpm = fpm_options(args.fpm, True)
    started = datetime.now(timezone.utc).isoformat()
    with tempfile.TemporaryDirectory(prefix="nx-sales-") as tmp:
        work = Path(tmp)
        app = work / "release"
        route, items, version = seed(args.core, app, work)
        framework = install_laravel(args.php, args.composer, app, work / "composer-home", inventory=True)
        state = work / "data.sqlite"
        init(args.php, app, state)
        # SQLite persists WAL on disk. Set the mode only on this new, unused test copy.
        with closing(sqlite3.connect(state)) as db:
            pragma = "PRAGMA journal_mode=WAL" if args.journal_mode == "wal" else "PRAGMA journal_mode=DELETE"
            observed = db.execute(pragma).fetchone()[0]
        with closing(sqlite3.connect(state)) as db:
            verify(observed == args.journal_mode == db.execute("PRAGMA journal_mode").fetchone()[0],
                   "The initialized test database did not retain its requested journal mode")
        grants = {scope + "_buyer": {"scope": scope, "token": secrets.token_urlsafe(32)} for scope in SCOPES}
        config = work / "grants.json"
        private_json(config, grants)
        initial = reconcile(state, items, {})
        with artisan_caches(args.php, app) as cached:
            with fpm_catalog_app(args.fpm, args.nginx, app, config, work / "gateway", inventory_db=state) as gateway:
                print("Starting timed inventory write stages", file=sys.stderr, flush=True)
                stages, final = measure_writes(gateway, state, route, items, grants, version, 5)
        verified = all(s["errors"] == 0 for s in stages)
    return {"status": "passed" if verified else "errors", "started_utc": started,
            "completed_utc": datetime.now(timezone.utc).isoformat(), "core_sha256": hashlib.sha256(Path(args.core).read_bytes()).hexdigest(),
            "php_runtime": php_version(args.php), "framework": framework["framework"], "fpm": fpm,
            "artisan": cached, "database": "SQLite local filesystem, full synchronous writes",
            "sqlite_journal_mode": observed, "fpm_workers": 2,
            "nginx_workers": 1, "load_host": host_limits(), "client_workers": CLIENTS, "client_queue_capacity": QUEUE_CAPACITY,
            "seconds_per_stage": 5, "workload": "two scope-bound buyers reserve one or two units using a new key per arrival",
            "measurement": "stage CPU and summed RSS cover both masters and all three workers; RSS includes shared pages per process",
            "source_postgres_removed": True, "opening": initial, "stages": stages, "final": final,
            "replay_after_fpm_restart_preserved_result_and_ledgers": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "php", "composer", "fpm", "nginx"):
        parser.add_argument("--" + name, type=executable, required=True)
    parser.add_argument("--journal-mode", choices=("delete", "wal"), default="delete",
                        help="journal mode for the new standalone test database")
    parser.add_argument("--output", type=Path)
    options = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(options)
    encoded = json.dumps(result, indent=2) + "\n"
    if options.output:
        options.output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")
    sys.exit(0 if result["status"] == "passed" else 1)
