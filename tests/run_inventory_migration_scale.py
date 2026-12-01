#!/usr/bin/env python3
"""Measure the standalone migration CLI against prepopulated, deterministic SQLite purchase histories."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk/standalone"))
from export_inventory import SEED_SCHEMA, write_runtime
from inventory_profile import compile_profile


def digest(value):
    return hashlib.sha256(value).hexdigest()


def make_release(path, label, opening, scenario):
    path.mkdir(mode=0o700)
    write_runtime(path)
    spec = json.loads((ROOT / "sdk/standalone/examples/inventory-reservation.json").read_bytes())
    definition = digest(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode())
    project = digest(b"offline inventory scale fixture")[:24]
    profile = compile_profile({"spec": spec, "version": 1, "mode": "production", "digest": definition},
                              project, "reserve_book")
    dataset = digest(f"{label}/{scenario}".encode())
    seed = path / "seed.sqlite"
    with closing(sqlite3.connect(seed)) as db, db:
        db.executescript(SEED_SCHEMA)
        db.execute("INSERT INTO meta VALUES (?)", (dataset,))
        db.executemany("INSERT INTO inventory VALUES (?,?,?)", opening)
    seed.chmod(0o400)
    manifest = {"format": "nexuscore.laravel-inventory.v1", "project_id": project, "definition_version": 1,
                "definition_digest": definition, **profile, "scopes": ["east", "west"], "dataset_id": dataset,
                "seed_sha256": digest(seed.read_bytes())}
    (path / "manifest.json").write_text(json.dumps(manifest))
    return manifest


def populate(path, quantity, opening):
    # Bulk SQL creates a historical fixture. Its insertion time does not measure
    # HTTP throughput. Each deterministic row represents a valid prior purchase.
    debits = [0] * len(opening)

    def sales():
        for index in range(quantity):
            pos = index % len(opening)
            item, scope, _ = opening[pos]
            yield str(UUID(int=index + 1)), item, 1 + index % 3, f"buyer_{index % 64}", scope

    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executemany("INSERT INTO reservations VALUES(?,?,?,?,?)", sales())
        db.executemany("INSERT INTO receipts VALUES(?,?,?,?,?,?)",
                       ((actor, f"buy-{i}", scope, item, units, sale)
                        for i, (sale, item, units, actor, scope) in enumerate(sales())))
        for index in range(quantity):
            debits[index % len(opening)] += 1 + index % 3
        db.executemany("UPDATE inventory SET units=units-? WHERE id=?",
                       ((debit, row[0]) for row, debit in zip(opening, debits)))
    return sum(debits)


def business_digest(path, receipt_table):
    queries = ("SELECT id,scope,units FROM inventory ORDER BY id",
               "SELECT id,item_id,quantity,principal,scope FROM reservations ORDER BY id",
               f"SELECT principal,idempotency_key,scope,item_id,quantity,reservation_id FROM {receipt_table}"
               " ORDER BY principal,idempotency_key")
    value = hashlib.sha256()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        for index, query in enumerate(queries):
            value.update(f"table {index}\n".encode())
            for row in db.execute(query):
                value.update(json.dumps(row, separators=(",", ":")).encode() + b"\n")
        balance = db.execute("SELECT sum(units) FROM inventory").fetchone()[0]
    return value.hexdigest(), balance


def measure(command):
    # wait4 returns this specific child's high-water RSS and CPU accounting.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        start = time.monotonic()
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=err)
        try:
            while True:
                done, status, usage = os.wait4(child.pid, os.WNOHANG)
                if done:
                    child.returncode = os.waitstatus_to_exitcode(status)
                    break
                if time.monotonic() - start > 300:
                    raise TimeoutError("Migration scale stage exceeded five minutes")
                time.sleep(0.01)
        finally:
            if child.returncode is None:
                child.kill()
                child.wait()
        elapsed = time.monotonic() - start
        out.seek(0)
        err.seek(0)
        if child.returncode:
            response = json.load(err)
            raise AssertionError("Migration stage failed: " + response["error"]["code"])
        outcome = json.load(out)
    # Linux reports KiB; macOS reports bytes.
    peak_bytes = usage.ru_maxrss if sys.platform == "darwin" else usage.ru_maxrss * 1024
    return outcome, {"wall_seconds": round(elapsed, 4), "user_cpu_seconds": round(usage.ru_utime, 4),
                     "system_cpu_seconds": round(usage.ru_stime, 4), "peak_rss_bytes": peak_bytes}


def scenario(work, items, purchases):
    opening_units = (purchases // items + 1) * 3 + 19
    opening = [(str(UUID(int=i + 1)), "west" if i % 2 else "east", opening_units) for i in range(items)]
    source, target = work / "previous", work / "successor"
    make_release(source, "source", opening, purchases)
    make_release(target, "target", opening, purchases)
    live, backup = work / "live.sqlite", work / "rollback.sqlite"
    shutil.copyfile(source / "seed.sqlite", live)
    live.chmod(0o600)
    total_debits = populate(live, purchases, opening)
    expected, balance = business_digest(live, "receipts")
    if balance != opening_units * items - total_debits:
        raise AssertionError("Initial ledger failed independent stock reconciliation")
    before = live.stat()
    cli = [sys.executable, str(target / "bin/migrate-inventory.py"), "--from-release", str(source),
           "--database", str(live), "--backup", str(backup), "--allow-manual-source"]
    measurements = {}
    for stage, arguments in [("planned", ["--plan"]), ("migrated", []), ("already_applied", [])]:
        result, measurements[stage] = measure(cli + arguments)
        if (result["status"] != stage or result["reservations"] != purchases or result["receipts"] != purchases
                or result["items"] != items or backup.exists() != (stage != "planned")):
            raise AssertionError("Unexpected migration result or rollback snapshot")
    if not os.path.samestat(before, live.stat()):
        raise AssertionError("Migration replaced the live database inode")
    if (business_digest(backup, "receipts") != (expected, balance)
            or business_digest(live, "inventory_receipts_v2") != (expected, balance)):
        raise AssertionError("Ledger or rollback business history changed during migration")
    return {"items": items, "purchases": purchases, "principals": 64, "seller_scopes": 2,
            "debit_units": total_debits, "closing_units": balance, "pre_migration_file_bytes": before.st_size,
            "rollback_file_bytes": backup.stat().st_size, "post_migration_file_bytes": live.stat().st_size,
            "matching_business_sha256": expected, "stages": measurements}


def run(base):
    started = datetime.now(timezone.utc).isoformat()
    runs = []
    for items, purchases in ((128, 10_000), (1_000, 100_000)):
        with tempfile.TemporaryDirectory(prefix="nx-ledger-scale-", dir=base) as work:
            runs.append(scenario(Path(work), items, purchases))
    return {"status": "passed", "started_utc": started, "completed_utc": datetime.now(timezone.utc).isoformat(),
            "fixture": "offline SQL-prepopulated v1 ledger, DELETE journal, one CLI process at a time",
            "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version, "platform": sys.platform,
            "business_hash_input": "all inventory, reservation and receipt columns in primary-key order",
            "scenarios": runs}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--work-dir", type=Path, help="directory on the filesystem to measure")
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    result = json.dumps(run(args.work_dir), indent=2) + "\n"
    if args.output:
        args.output.write_text(result)
    print(result, end="")
