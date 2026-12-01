#!/usr/bin/env python3
"""Exercise exclusive SQLite initialization and recovery of the inventory seed's publication."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
from threading import Barrier
from uuid import uuid4

from releases import verify
from run_database_recovery import executable
from run_laravel_inventory import ROOT, init
from run_standalone_flask import clean_env


def run(php, example):
    with tempfile.TemporaryDirectory(prefix="nx-inventory-init-") as temp:
        work = Path(temp)
        app = work / "app"
        (app / "bin").mkdir(parents=True, mode=0o700)
        for name in ("bin/init-inventory.php", "inventory.php"):
            trusted = ROOT / "sdk/standalone/laravel_inventory" / name
            verify((example / name).read_bytes() == trusted.read_bytes(), "Use the current generated inventory example")
            shutil.copyfile(trusted, app / name)
        for name in ("seed.sqlite", "manifest.json"):
            shutil.copyfile(example / name, app / name)
        manifest_path = app / "manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        seed_digest = hashlib.sha256((app / "seed.sqlite").read_bytes()).hexdigest()
        verify(manifest["format"] == "nexuscore.laravel-inventory.v1" and manifest["seed_sha256"] == seed_digest,
               "Expected an intact generated inventory seed")

        directory = work / "state"
        directory.mkdir(mode=0o700)
        db_path = directory / "live.sqlite"
        manifest_path.write_text(json.dumps({**manifest, "dataset_id": secrets.token_hex(32)}))
        init(php, app, db_path, accepted=False)
        verify(not db_path.exists(), "Initialization published a seed from another dataset")
        manifest_path.write_text(json.dumps(manifest))
        env = {**clean_env(), "NEXUS_INVENTORY_DB": str(db_path)}

        ready = Barrier(12)

        def initialize(_):
            ready.wait(timeout=10)
            child = subprocess.run([php, "bin/init-inventory.php"], cwd=app, env=env, timeout=15, capture_output=True)
            return child.returncode

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(initialize, range(12)))
        verify(sorted(results) == [0] + [1] * 11, "Concurrent initializers must publish the database exactly once")
        inode = db_path.stat().st_ino
        verify(db_path.stat().st_mode & 0o777 == 0o600 and db_path.stat().st_nlink == 1,
               "Published database has unexpected permissions or aliases")
        init(php, app, db_path, accepted=False)

        # Create the on-disk state left if link() succeeded and the publisher died before unlink().
        label = hashlib.sha256((str(db_path) + "|" + manifest["dataset_id"]).encode()).hexdigest()
        staging_name = directory / (".inventory-init-" + label + "-" + secrets.token_hex(16))
        operator_alias = directory / "operator-copy"
        os.link(db_path, operator_alias)
        init(php, app, db_path, accepted=False)
        verify(operator_alias.exists(), "Initialization removed an operator-owned hard link")
        operator_alias.unlink()
        os.link(db_path, staging_name)
        with db_path.open("rb") as publisher:
            fcntl.flock(publisher, fcntl.LOCK_EX)
            init(php, app, db_path, accepted=False)
            verify(staging_name.exists(), "Concurrent recovery removed an active publisher's staging name")
        init(php, app, db_path)
        verify(not staging_name.exists() and db_path.stat().st_ino == inode and db_path.stat().st_nlink == 1
               and hashlib.sha256(db_path.read_bytes()).hexdigest() == seed_digest,
               "Recovery changed the published file or left a live staging name")

        # Model a committed reservation and receipt. HTTP/FPM coverage is in run_laravel_inventory.py.
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            item, scope = db.execute("SELECT id,scope FROM inventory WHERE units>0 LIMIT 1").fetchone()
            reservation = str(uuid4())
            db.execute("UPDATE inventory SET units=units-1 WHERE id=?", (item,))
            db.execute("INSERT INTO reservations(id,item_id,quantity,principal,scope) VALUES(?,?,1,'buyer',?)",
                       (reservation, item, scope))
            db.execute("INSERT INTO receipts(principal,idempotency_key,scope,item_id,quantity,reservation_id) "
                       "VALUES('buyer','once',?,?,1,?)", (scope, item, reservation))
        committed = hashlib.sha256(db_path.read_bytes()).hexdigest()
        os.link(db_path, staging_name)
        init(php, app, db_path, accepted=False)
        verify(staging_name.exists() and db_path.stat().st_ino == inode
               and hashlib.sha256(db_path.read_bytes()).hexdigest() == committed != seed_digest,
               "Initialization changed an existing reservation database")
    return {"result": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(), "seed_sha256": seed_digest,
            "simultaneous_initializers": 12, "successful_publications": results.count(0), "published_mode": "0600",
            "wrong_dataset_refused": True, "existing_database_refused": True, "active_publisher_lock_preserved": True,
            "operator_hardlink_preserved": True, "simulated_post_link_interruption": True,
            "rerun_preserved_final_inode_and_seed": True, "committed_reservation_and_receipt_preserved": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--php", type=executable, required=True)
    parser.add_argument("--example", type=Path, required=True, help="generated inventory bookstore")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps(run(args.php, args.example), indent=2) + "\n"
    if args.output:
        args.output.write_text(report)
    print(report, end="")
