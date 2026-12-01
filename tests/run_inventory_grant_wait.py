#!/usr/bin/env python3
"""Rotate inventory grants while real Laravel workers wait for a SQLite write transaction."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import sqlite3
import sys
import tempfile
import time

from php_catalog_fixture import install_laravel
from releases import verify
from run_database_recovery import executable, interrupt
from run_laravel_inventory import completed, denied, execute, init, replace_grants
from run_php_fpm_catalog import fpm_catalog_app, wait_for

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk/standalone"))
from export_inventory import write_runtime


def database_worker(workers, state):
    """Identify a request that has opened this particular test database after authentication."""
    target = state.stat()
    for pid in workers:
        for fd in Path(f"/proc/{pid}/fd").iterdir():
            try:
                info = fd.stat()
            except FileNotFoundError:
                continue
            if (info.st_dev, info.st_ino) == (target.st_dev, target.st_ino):
                return pid
    return None


def balances(state, item):
    with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)) as db:
        return (db.execute("SELECT units FROM inventory WHERE id = ?", (item,)).fetchone()[0],
                db.execute("SELECT count(*) FROM reservations").fetchone()[0],
                db.execute("SELECT count(*) FROM receipts").fetchone()[0])


def rotate_while_waiting(gateway, state, keys_file, route, item, key, old, new):
    workers = gateway.workers()
    wait_for(lambda: database_worker(workers, state) is None, "A worker still held the database before this request")
    start = time.monotonic()
    with closing(sqlite3.connect(state)) as blocker, ThreadPoolExecutor(1) as pool:
        blocker.execute("BEGIN IMMEDIATE")
        request = pool.submit(execute, gateway.base, route, old["token"], item, 1, key)
        try:
            wait_for(lambda: database_worker(workers, state), "No admitted HTTP worker opened the locked database", 3)
            verify(not request.done(), "The request completed before the test's write lock was released")
            replace_grants(keys_file, {"buyer": new})
            rotated = time.monotonic()
        finally:
            blocker.rollback()
        result = request.result(timeout=7)
    denied(result, 403, "forbidden")
    return {"worker_had_database_open_before_rotation": True, "queued_request_http": result[0],
            "rotation_after_request_start_ms": round((rotated - start) * 1000, 3),
            "completion_after_rotation_ms": round((time.monotonic() - rotated) * 1000, 3)}


def run(args):
    if not Path("/proc/self/fd").is_dir() or os.geteuid() == 0:
        raise RuntimeError("Use an unprivileged Linux account that can inspect its own PHP-FPM worker descriptors")
    with tempfile.TemporaryDirectory(prefix="nx-keywait-") as tmp:
        work = Path(tmp)
        app = work / "app"
        app.mkdir(mode=0o700)
        write_runtime(app)
        # Use the checkout's templates and only the seed and descriptor from the supplied synthetic export.
        for name in ("manifest.json", "seed.sqlite"):
            source = args.example / name
            verify(source.is_file() and not source.is_symlink(), "Expected regular synthetic export files")
            shutil.copyfile(source, app / name)
        manifest = json.loads((app / "manifest.json").read_bytes())
        verify(manifest["operation"] == "reserve_book" and set(manifest["scopes"]) == {"east", "west"},
               "Supply the exported two-shop test fixture")
        installation = install_laravel(args.php, args.composer, app, work / "composer", inventory=True)
        state = work / "state.sqlite"
        init(args.php, app, state)
        with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT id FROM inventory WHERE scope = 'east' AND units = 4").fetchall()
            verify(len(rows) == 1, "Expected the known east-shop inventory item")
        item = rows[0][0]
        route = "/v1/projects/" + manifest["project_id"] + "/operations/" + manifest["operation"]
        keys = work / "keys.json"
        old = {"scope": "east", "token": secrets.token_urlsafe(32)}
        fresh = {"scope": "east", "token": secrets.token_urlsafe(32)}
        moved = {"scope": "west", "token": fresh["token"]}
        replace_grants(keys, {"buyer": old})
        verify(balances(state, item) == (4, 0, 0), "Unexpected opening inventory")
        with fpm_catalog_app(args.fpm, args.nginx, app, keys, work / "gateway", inventory_db=state) as gateway:
            write = rotate_while_waiting(gateway, state, keys, route, item, "reservation", old, fresh)
            verify(balances(state, item) == (4, 0, 0), "Revoked pending operation changed inventory")
            receipt = execute(gateway.base, route, fresh["token"], item, 1, "reservation")
            completed(receipt, item)
            verify(balances(state, item) == (3, 1, 1), "Fresh key failed to commit exactly once")
            replay = rotate_while_waiting(gateway, state, keys, route, item, "reservation", fresh, moved)
            verify(balances(state, item) == (3, 1, 1), "Queued replay altered the ledger")
            replace_grants(keys, {"buyer": fresh})
            verify(execute(gateway.base, route, fresh["token"], item, 1, "reservation") == receipt,
                   "Restored principal and scope failed to recover their original receipt")
            verify(balances(state, item) == (3, 1, 1), "Restored replay changed stock or the ledger")
    return {"result": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
            "framework": installation["framework"], "database_fixture": "private copy of exported two-seller bookstore",
            "new_write_token_rotated": write, "committed_receipt_scope_reassigned": replay,
            "opening_units": 4, "closing_units": 3, "final_reservations": 1, "final_receipts": 1,
            "restored_scope_replayed_exact_response": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for opt in ("php", "composer", "fpm", "nginx"):
        parser.add_argument("--" + opt, required=True, type=executable)
    parser.add_argument("--example", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = json.dumps(run(args), indent=2) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
