#!/usr/bin/env python3
"""Move one live inventory ledger in place to the compatible release containing this command."""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys

# An installed release can be mounted read-only. Running this command must not
# add Python cache files beside the trusted migration helpers.
sys.dont_write_bytecode = True
from ledger_backup import (
    check_existing_backup,
    snapshot,
    validate_paths,
    verify_live_identity,
    verify_published_backup,
)
from ledger_verify import HISTORY_SQL, check_compatibility, load_release, release_sha256, verify_ledger


BUSY_SECONDS = 5


class MigrationArguments(argparse.ArgumentParser):
    def error(self, message):
        # Supplied argument text and paths may be private to the operator.
        self.exit(2, json.dumps({"error": {"code": "invalid_arguments",
                          "message": "Supply --from-release, --database and --backup. See --help."}}) + "\n")


class MigrationError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def lock_contention(error):
    return (getattr(error, "sqlite_errorcode", 0) & 255) in (sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY)


@contextmanager
def errors_as(code, message):
    try:
        yield
    except (OSError, ValueError, sqlite3.Error, RecursionError) as exc:
        if lock_contention(exc):
            raise MigrationError("ledger_busy", "The ledger is busy. Retry the same migration.") from None
        raise MigrationError(code, message) from None


def active_dataset(db):
    meta = db.execute("SELECT type FROM sqlite_schema WHERE name='meta'").fetchall()
    if meta != [("table",)]:
        raise MigrationError("invalid_ledger", "The ledger has no valid dataset metadata.")
    values = db.execute("SELECT dataset_id FROM meta LIMIT 2").fetchall()
    if len(values) != 1 or not isinstance(values[0][0], str):
        raise MigrationError("invalid_ledger", "The ledger must have exactly one dataset identity.")
    return values[0][0]


def ledger_counts(db, release):
    with errors_as("invalid_ledger", "Ledger structure, balances or receipts differ from the selected release."):
        return verify_ledger(db, release)


def result(status, source, target, counts, sequence, backup_sha=None):
    data = {"status": status, "source_dataset": source.manifest["dataset_id"],
            "target_dataset": target.manifest["dataset_id"], "sequence": sequence,
            "ledger_version": counts["storage_version"], "items": counts["items"],
            "reservations": counts["reservations"], "receipts": counts["receipts"]}
    if backup_sha is not None:
        data["backup_sha256"] = backup_sha
    return data


def already_applied(db, source, target, backup):
    counts = ledger_counts(db, target)
    if counts["storage_version"] == 2:
        head = db.execute("""
            SELECT sequence, source_dataset, target_dataset, source_release_sha256,
                   target_release_sha256, backup_sha256
            FROM inventory_migrations ORDER BY sequence DESC LIMIT 1
        """).fetchone()
        expected = (source.manifest["dataset_id"], target.manifest["dataset_id"],
                    release_sha256(source), release_sha256(target))
        if head and head[1:5] == expected:
            with errors_as("backup_unavailable", "Supply the retained rollback copy recorded for this migration."):
                verify_published_backup(backup, head[5])
            return result("already_applied", source, target, counts, head[0], head[5])
    raise MigrationError("ledger_conflict", "This target is already active with a different migration history.")


def transition(db, source, target, database, backup, identity, plan):
    source_id, target_id = source.manifest["dataset_id"], target.manifest["dataset_id"]
    current = active_dataset(db)
    if current == target_id:
        return already_applied(db, source, target, backup)
    if current != source_id:
        raise MigrationError("ledger_conflict", "The active ledger does not belong to the selected source release.")
    counts = ledger_counts(db, source)
    sequence = 1
    if counts["storage_version"] == 2:
        visited = db.execute("""
            SELECT 1 FROM inventory_migrations WHERE source_dataset=? OR target_dataset=? LIMIT 1
        """, (target_id, target_id)).fetchone()
        if visited:
            raise MigrationError("ledger_conflict", "A retired dataset cannot become active again.")
        sequence = db.execute("SELECT max(sequence) FROM inventory_migrations").fetchone()[0] + 1
    if plan:
        with errors_as("backup_unavailable", "The existing rollback copy does not match this live ledger. Choose a new backup path."):
            check_existing_backup(db, backup)
        return result("planned", source, target, counts, sequence)

    with errors_as("backup_unavailable", "Could not publish or verify the rollback copy. Use an unused private backup path if the ledger changed."):
        backup_sha = snapshot(database, backup, (source.root, target.root), identity)
    if counts["storage_version"] == 1:
        # A legacy buyer may already have passed its dataset check and be waiting
        # on our writer lock. Legacy SQL must fail before it can debit this ledger.
        db.execute("ALTER TABLE receipts RENAME TO inventory_receipts_v2")
        db.execute(HISTORY_SQL)
        db.execute("PRAGMA user_version=2")
    db.execute("""
        INSERT INTO inventory_migrations(sequence, source_dataset, target_dataset, source_release_sha256,
                                         target_release_sha256, backup_sha256)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (sequence, source_id, target_id, release_sha256(source), release_sha256(target), backup_sha))
    if db.execute("UPDATE meta SET dataset_id=? WHERE dataset_id=?", (target_id, source_id)).rowcount != 1:
        raise MigrationError("ledger_conflict", "The ledger identity changed during the migration.")
    checked = ledger_counts(db, target)
    return result("migrated", source, target, checked, sequence, backup_sha)


def migrate(from_release, database, backup, plan, allow_manual_source):
    target_dir = Path(__file__).resolve(strict=True).parents[1]
    with errors_as("invalid_release", "Supply compatible, intact source and target inventory releases."):
        source_dir = Path(os.path.abspath(from_release))
        if source_dir != from_release.resolve(strict=True):
            raise ValueError("Use a source release directory without symlinks.")
        source = load_release(source_dir)
        target = load_release(target_dir)
        check_compatibility(source, target)
    if source.handoff is None and target.handoff is None and not allow_manual_source:
        raise MigrationError("manual_source_approval_required",
                             "Both source handoff receipts are absent. If the native stock writers were independently "
                             "drained, confirm the manual handoff with --allow-manual-source.")
    with errors_as("invalid_path", "Use canonical private ledger and backup paths outside both releases."):
        validate_paths(database, backup, (source.root, target.root))
        identity = database.lstat()
    mode = "ro" if plan else "rw"
    with errors_as("storage_unavailable", "Could not inspect or commit the live ledger. Check storage and retry the same request."):
        with closing(sqlite3.connect(database.as_uri() + "?mode=" + mode, uri=True,
                                     isolation_level=None, timeout=BUSY_SECONDS)) as db:
            # Valid inventory records are small. A damaged oversized cell must not
            # be materialized in the operator process during the full-ledger scan.
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1 << 20)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            if plan:
                db.execute("PRAGMA query_only=ON")
            else:
                db.execute("PRAGMA synchronous=EXTRA")
            if db.execute("PRAGMA journal_mode").fetchone()[0] not in ("delete", "truncate", "persist", "wal"):
                raise MigrationError("invalid_ledger", "The ledger needs a durable SQLite journal mode.")
            db.execute("BEGIN" if plan else "BEGIN IMMEDIATE")
            # Closing the connection rolls back an interrupted transaction. This
            # lock covers validation, the independent backup reader and cutover.
            verify_live_identity(database, identity)
            outcome = transition(db, source, target, database, backup, identity, plan)
            verify_live_identity(database, identity)
            if outcome["status"] == "migrated":
                with errors_as("backup_unavailable", "The verified rollback copy must remain available through commit."):
                    verify_published_backup(backup, outcome["backup_sha256"])
            db.commit()
            return outcome


def main():
    parser = MigrationArguments(description=__doc__, allow_abbrev=False)
    parser.add_argument("--from-release", required=True, type=Path, help="trusted currently deployed release directory")
    parser.add_argument("--database", required=True, type=Path, help="absolute path to the existing private live ledger")
    parser.add_argument("--backup", required=True, type=Path, help="absolute path for the retained pre-migration database")
    parser.add_argument("--plan", action="store_true", help="check compatibility against a committed read snapshot")
    parser.add_argument("--allow-manual-source", action="store_true",
                        help="confirm independent source write drain for two intentionally unguarded releases")
    options = parser.parse_args()
    os.umask(0o077)
    try:
        outcome = migrate(options.from_release, options.database, options.backup, options.plan, options.allow_manual_source)
    except MigrationError as error:
        print(json.dumps({"error": {"code": error.code, "message": str(error)}}), file=sys.stderr)
        return 1
    print(json.dumps(outcome, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
