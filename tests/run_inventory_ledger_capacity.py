#!/usr/bin/env python3
"""Reject SQLite growth after publishing a rollback file, then recover the same live purchase."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import resource
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from php_catalog_fixture import install_laravel
from releases import verify
from run_inventory_ledger_recovery import PREVIOUS_RUNTIME, command, ledger, run_operator, sha, sibling
from run_laravel_inventory import completed, execute, init, replace_grants
from run_php_fpm_catalog import fpm_catalog_app
from run_queue_recovery import executable, interrupt
from run_standalone_flask import clean_env


def run(args):
    sample = args.example.resolve(strict=True)
    verify(sha(sample / "inventory.php") == PREVIOUS_RUNTIME, "Use a trusted ce124b2 guarded inventory export")
    verify(os.geteuid() != 0 and os.getenv("COMPOSER_DISABLE_NETWORK") == "1",
           "Use an unprivileged Linux account with an offline Composer cache")
    with TemporaryDirectory(prefix="nx-ledger-capacity-") as folder:
        work = Path(folder)
        old, new = work / "old", work / "new"
        shutil.copytree(sample, old)
        target_id = sibling(old, new)
        for app in (old, new):
            install_laravel(args.php, args.composer, app, work / "composer-home", inventory=True)
        live, backup = work / "live.sqlite", work / "rollback.sqlite"
        init(args.php, old, live)
        manifest = json.loads((old / "manifest.json").read_bytes())
        route = f"/v1/projects/{manifest['project_id']}/operations/{manifest['operation']}"
        with closing(sqlite3.connect(live)) as db:
            verify(db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",), "Expected DELETE journaling")
            item, scope = db.execute("SELECT id,scope FROM inventory WHERE units>=2 ORDER BY id LIMIT 1").fetchone()
        grants = work / "grants.json"
        bearer = secrets.token_urlsafe(32)
        replace_grants(grants, {"book_buyer": {"token": bearer, "scope": scope}})
        cmd = command(old, new, live, backup)
        before_inode = live.stat().st_ino

        def purchase(gateway):
            return execute(gateway.base, route, bearer, item, 1, "snapshot-capacity-test")

        with fpm_catalog_app(args.fpm, args.nginx, old, grants, work / "gateway-old", inventory_db=live) as source:
            original = purchase(source)
            receipt = completed(original, item)
            with closing(sqlite3.connect(live, isolation_level=None)) as db:
                db.execute("VACUUM")
                verify(db.execute("PRAGMA freelist_count").fetchone() == (0,), "Fixture must require new schema pages")
            initial = ledger(live)
            limit = live.stat().st_size
            # The snapshot fits exactly. The expanded v2 schema needs extra pages.
            # Restrict only this CLI subprocess, leaving the filesystem and HTTP service ordinary capacity.
            attempt = subprocess.run([sys.executable, "-B", __file__, "--cap-child", str(limit), *cmd],
                                     capture_output=True, env=clean_env(), timeout=30)
            verify(attempt.returncode == 1 and not attempt.stdout and
                   json.loads(attempt.stderr)["error"]["code"] == "storage_unavailable",
                   "The size-limited operator did not report the failed transaction")
            verify(backup.exists() and backup.stat().st_size == limit and backup.stat().st_mode & 0o777 == 0o400,
                   "The complete rollback snapshot should already be published")
            first_hash, rollback_inode = sha(backup), backup.stat().st_ino
            verify(initial == ledger(backup) == ledger(live) and len(initial[3]) == len(initial[4]) == 1
                   and initial[3][0][0] == receipt and purchase(source) == original,
                   "A capacity failure changed the live purchase, its receipt, or the rollback ledger")
        applied = run_operator(cmd, success=True)
        verify(applied["status"] == "migrated" and applied["backup_sha256"] == first_hash and
               backup.stat().st_ino == rollback_inode and live.stat().st_ino == before_inode,
               "Removing the capacity limit failed to complete the original migration")
        with fpm_catalog_app(args.fpm, args.nginx, new, grants, work / "gateway-new", inventory_db=live) as target:
            verify(purchase(target) == original, "New runtime failed to return the acknowledged original receipt")
        current = ledger(live)
        verify(current[0] == 2 and current[1] == target_id and current[2:] == initial[2:]
               and sha(backup) == first_hash and live.stat().st_size > limit,
               "Confirmed balances, reservations or receipts differ after retry")
        return {"status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
                "fixture": "guarded predecessor and a compatible local successor dataset",
                "predecessor_runtime_sha256": PREVIOUS_RUNTIME, "migration_cli_sha256": sha(new / "bin/migrate-inventory.py"),
                "backup_helper_sha256": sha(new / "bin/ledger_backup.py"), "journal_mode": "delete",
                "child_file_size_limit_bytes": limit, "backup_bytes": backup.stat().st_size,
                "successor_database_bytes": live.stat().st_size, "limited_cli_error": "storage_unavailable",
                "original_receipt_http_before_and_after_failure": [200, 200], "same_command_after_capacity_restored": True,
                "backup_inode_and_sha_preserved": True, "live_inode_preserved": True,
                "confirmed_reservations": len(current[3]), "matching_receipts": len(current[4]),
                "target_replay_http": 200, "confirmed_balance_matches_rollback": True}


if __name__ == "__main__":
    if sys.argv[1:2] == ["--cap-child"]:
        size = int(sys.argv[2])
        resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        os.execv(sys.executable, [sys.executable, "-B", *sys.argv[3:]])
    cli = argparse.ArgumentParser(description=__doc__)
    for flag in ("php", "composer", "fpm", "nginx"):
        cli.add_argument("--" + flag, type=executable, required=True)
    cli.add_argument("--example", type=Path, required=True)
    cli.add_argument("--output", type=Path)
    opts = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    evidence = json.dumps(run(opts), indent=2) + "\n"
    if opts.output:
        opts.output.write_text(evidence, encoding="utf-8")
    print(evidence, end="")
