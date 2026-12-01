#!/usr/bin/env python3
"""Buy stock before and after migrating an active Laravel ledger, reconciling every response."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from load import host_limits
from php_catalog_fixture import install_laravel
from releases import verify
from run_inventory_ledger_migration import capture_releases
from run_inventory_write_load import OPENING_UNITS, SCOPES, measure_writes, reconcile
from run_laravel_inventory import init
from run_php_fpm_catalog import fpm_catalog_app
from run_php_fpm_load import artisan_caches, fpm_options
from run_queue_recovery import executable, interrupt
from run_standalone_catalog import private_json


def migrate(source, target, live, backup, *flags):
    start = perf_counter()
    p = subprocess.run([sys.executable, "-B", target / "bin/migrate-inventory.py", "--from-release", source,
                        "--database", live, "--backup", backup, *flags], capture_output=True, timeout=120)
    verify(p.returncode == 0, "Ledger migration command failed")
    payload = json.loads(p.stdout)
    return payload, round((perf_counter() - start) * 1000, 3)


def run(args):
    verify(os.geteuid() != 0 and os.getenv("COMPOSER_DISABLE_NETWORK") == "1" and os.getenv("COMPOSER_CACHE_DIR"),
           "Use the unprivileged loopback PHP-FPM fixture and offline Composer cache")
    started = datetime.now(timezone.utc).isoformat()
    fpm_info = fpm_options(args.fpm, True)
    with TemporaryDirectory(prefix="nx-ledger-load-") as temp:
        work = Path(temp)
        source, target = work / "old", work / "new"
        items, route, capture = capture_releases(args.core, args.previous_source, work, [source, target],
                                                 {s: OPENING_UNITS for s in SCOPES})
        live, backup = work / "ledger.sqlite", work / "before-upgrade.sqlite"
        grants = {s + "_buyer": {"scope": s, "token": secrets.token_urlsafe(32)} for s in SCOPES}
        config = work / "grants.json"
        private_json(config, grants)
        expected = {}
        for app in (source, target):
            install_laravel(args.php, args.composer, app, work / "composer-home", inventory=True)
        init(args.php, source, live)
        with closing(sqlite3.connect(live)) as db:
            verify(db.execute("PRAGMA journal_mode=" + args.journal_mode).fetchone()[0] == args.journal_mode,
                   "Fixture could not use the requested SQLite journal")
        identity = (live.stat().st_dev, live.stat().st_ino)
        version = str(json.loads((source / "manifest.json").read_bytes())["definition_version"])

        def campaign(app, label):
            with artisan_caches(args.php, app), fpm_catalog_app(args.fpm, args.nginx, app, config,
                                                                 work / ("fpm-" + label), inventory_db=live) as gateway:
                stages, summary = measure_writes(gateway, live, route, items, grants, version, args.seconds,
                                                 expected=expected, key_prefix=label)
                verify(all(s["errors"] == 0 for s in stages), "One or more transmitted sales failed validation")
                return stages, summary

        old_stages, before = campaign(source, "old")
        plan, plan_ms = migrate(source, target, live, backup, "--plan")
        verify(plan["status"] == "planned" and plan["reservations"] == before["reservations"] and not backup.exists(),
               "Dry run reported the wrong ledger or published a rollback file")
        applied, commit_ms = migrate(source, target, live, backup)
        verify(applied["status"] == "migrated" and applied["ledger_version"] == 2
               and applied["source_dataset"] == plan["source_dataset"] and applied["target_dataset"] == plan["target_dataset"]
               and (live.stat().st_dev, live.stat().st_ino) == identity, "Wrong activation or a replaced live ledger")
        verify(reconcile(live, items, expected) == before and reconcile(backup, items, expected, immutable=True) == before,
               "Opening target ledger or original rollback copy differs from the old HTTP receipts")
        backup_hash = hashlib.sha256(backup.read_bytes()).hexdigest()
        new_stages, after = campaign(target, "new")
        replay, replay_ms = migrate(source, target, live, backup)
        verify(replay["status"] == "already_applied" and replay["backup_sha256"] == applied["backup_sha256"] == backup_hash
               and reconcile(live, items, expected) == after and hashlib.sha256(backup.read_bytes()).hexdigest() == backup_hash,
               "Repeating a committed upgrade changed the live ledger or original snapshot")
        # Include counts and timing; command output can contain temporary operator paths.
        return {"status": "passed", "started_utc": started, "completed_utc": datetime.now(timezone.utc).isoformat(),
                "core_sha256": hashlib.sha256(Path(args.core).read_bytes()).hexdigest(), "host": host_limits(),
                "two_native_exports": capture["export_dataset_count"], "journal_mode": args.journal_mode, "fpm": fpm_info,
                "seconds_per_stage": args.seconds, "before_upgrade_stages": old_stages, "after_upgrade_stages": new_stages,
                "predecessor_confirmed": before, "successor_confirmed": after, "same_live_inode": True,
                "backup_matches_all_predecessor_receipts": True, "backup_bytes": backup.stat().st_size,
                "operator_command_wall_ms": {"plan": plan_ms, "migrate_including_snapshot": commit_ms, "retry": replay_ms},
                "old_purchase_replayed_on_target_after_restart": True, "backup_unchanged_after_new_sales": True}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for option in ("core", "fpm", "nginx", "php", "composer"):
        cli.add_argument("--" + option, type=executable, required=True)
    cli.add_argument("--previous-source", type=Path, required=True)
    cli.add_argument("--journal-mode", choices=("delete", "wal"), default="delete")
    cli.add_argument("--seconds", type=int, choices=range(1, 11), default=3)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = json.dumps(run(args), indent=2) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
