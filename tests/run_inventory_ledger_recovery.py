#!/usr/bin/env python3
"""Interrupt an in-place SQLite ledger migration and race live, previously admitted Laravel callers."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import resource
import runpy
import secrets
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
from time import monotonic, sleep

from local_client import Api
from lost_response import drop_committed_response
from php_catalog_fixture import install_laravel
from releases import verify
from run_database_recovery import executable, interrupt
from run_inventory_grant_wait import database_worker
from run_laravel_inventory import completed, denied, execute, init, replace_grants
from run_php_fpm_catalog import fpm_catalog_app, wait_for
from run_standalone_flask import clean_env

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk/standalone"))
from export_inventory import write_runtime

PREVIOUS_RUNTIME = "a0f4af581e2763193d476cf33e41f0365b38bb5e6e09fbc4d67d35e133db291c"


def sha(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def readonly(path):
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def ledger(path):
    with closing(readonly(path)) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        verify(version in (0, 2), "Unknown storage layout")
        receipt_table = "receipts" if version == 0 else "inventory_receipts_v2"
        verify(db.execute("PRAGMA integrity_check(1)").fetchone() == ("ok",) and
               db.execute("PRAGMA foreign_key_check").fetchone() is None, "Database integrity check failed")
        rows = db.execute("SELECT id,item_id,quantity,principal,scope FROM reservations ORDER BY id").fetchall()
        receipts = db.execute(f"SELECT reservation_id,item_id,quantity,principal,scope,idempotency_key "
                              f"FROM {receipt_table} ORDER BY reservation_id").fetchall()
        verify([r[:-1] for r in receipts] == rows, "A reservation and its receipt disagree")
        return (version, db.execute("SELECT dataset_id FROM meta").fetchone()[0],
                dict(db.execute("SELECT id,units FROM inventory")), rows, receipts)


def sibling(old, new):
    """Give the fault-timing fixture independent export IDs and identical, trusted scoped opening data."""
    new.mkdir(mode=0o700)
    write_runtime(new)
    manifest = json.loads((old / "manifest.json").read_bytes())
    capture = json.loads((old / "handoff.json").read_bytes())
    verify(manifest["seed_sha256"] == capture["seed_sha256"] == sha(old / "seed.sqlite"),
           "Supply an intact previously exported guarded bookstore")
    dataset = secrets.token_hex(32)
    seed = new / "seed.sqlite"
    with closing(readonly(old / "seed.sqlite")) as original, closing(sqlite3.connect(seed)) as db:
        original.backup(db)
        with db:
            db.execute("UPDATE meta SET dataset_id = ?", (dataset,))
    seed.chmod(0o400)
    for name, record in (("manifest.json", manifest), ("handoff.json", capture)):
        path = new / name
        path.write_text(json.dumps({**record, "dataset_id": dataset, "seed_sha256": sha(seed)}, indent=2) + "\n")
        path.chmod(0o600)
    return dataset


def traced_operator(dbpath, markers, stop_names, command):
    """Test subprocess only. Let SQLite execute the shipped operator's original SQL in its real process."""
    remaining = set(stop_names.split(","))
    def stop_at(name):
        if name in remaining:
            remaining.remove(name)
            (markers / name).touch(exist_ok=False)
            os.kill(os.getpid(), signal.SIGSTOP)

    fsync = os.fsync
    def observed_fsync(fd):
        fsync(fd)
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if path.parent == dbpath.parent and path.name.startswith(".inventory-migration-"):
            stop_at("staged")
    os.fsync = observed_fsync

    connect = sqlite3.connect
    def observed(*args, **kwargs):
        connection = connect(*args, **kwargs)
        filename = connection.execute("PRAGMA database_list").fetchone()[2]
        if filename and os.path.samefile(filename, dbpath):
            def trace(sql):
                if connection.in_transaction:
                    if sql.strip().upper() in ("END", "END TRANSACTION", "COMMIT", "COMMIT TRANSACTION"):
                        stop_at("precommit")
                    else:
                        stop_at("locked")
            connection.set_trace_callback(trace)
        return connection
    sqlite3.connect = observed
    class Output:
        def write(self, data):
            if data.strip():
                stop_at("reply")
            return sys.__stdout__.write(data)

        def flush(self):
            sys.__stdout__.flush()
    sys.stdout = Output()
    sys.argv = command
    sys.path.insert(0, str(Path(command[0]).parent))
    runpy.run_path(command[0], run_name="__main__")


def command(source, target, db, backup):
    return [str(target / "bin/migrate-inventory.py"), "--from-release", str(source),
            "--database", str(db), "--backup", str(backup)]


def run_operator(args, success):
    env = clean_env()
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    result = subprocess.run([sys.executable, *args], capture_output=True, env=env, timeout=20)
    verify((result.returncode == 0) == success, f"Unexpected migration CLI exit {result.returncode}")
    return json.loads(result.stdout) if success else json.loads(result.stderr)["error"]["code"]


@contextmanager
def operator_process(cmd, state, marker=None, events=()):
    if marker:
        marker.mkdir(mode=0o700)
        argv = [__file__, "--trace", str(state), str(marker), ",".join(events), *cmd]
    else:
        argv = cmd
    with subprocess.Popen([sys.executable, "-B", *argv], env=clean_env(), stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def reached(proc, marker):
    deadline = monotonic() + 12
    while monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"Operator exited {proc.returncode} before {marker.name}: "
                                 + proc.stderr.read(400).decode(errors="replace"))
        if marker.is_file():
            # The scheduler may see the marker just before the child sends SIGSTOP.
            status = Path(f"/proc/{proc.pid}/status").read_text()
            if "State:\tT" in status:
                return
        sleep(.01)
    raise AssertionError("Operator timed out before " + marker.name)


def cut(proc):
    proc.kill()
    stdout, _ = proc.communicate(timeout=5)
    verify(proc.returncode == -signal.SIGKILL and not stdout, "Interrupted command acknowledged a migration")


def abort_before_commit(cmd, state, markers):
    with operator_process(cmd, state, markers, ("precommit",)) as child:
        reached(child, markers / "precommit")
        cut(child)


def queue_requests(gateway, state, route, bearer, item, before_continue):
    workers = gateway.workers()
    with ThreadPoolExecutor(2) as pool:
        verify(len(workers) == 2 and all(database_worker([p], state) is None for p in workers),
               "Expected two idle legacy workers")
        calls = [pool.submit(execute, gateway.base, route, bearer, item, 1, key)
                 for key in ("first-purchase", "queued-new")]
        def sqlite_waiting(pid):
            # SQLite's busy handler sleeps while BEGIN IMMEDIATE waits on the existing writer.
            return (database_worker([pid], state) == pid and
                    Path(f"/proc/{pid}/wchan").read_text().strip().endswith("nanosleep"))
        wait_for(lambda: all(sqlite_waiting(pid) for pid in workers),
                 "Both admitted HTTP workers must wait for the SQLite writer", 3)
        verify(all(not call.done() for call in calls), "Request returned before the migration decision")
        before_continue()
        for call in calls:
            denied(call.result(timeout=8), 503, "inventory_unavailable")


def exercise(args, releases, dataset, work, mode):
    old, new, final, competitor = releases
    work.mkdir(mode=0o700)
    data = work / "live.sqlite"
    init(args.php, old, data)
    with closing(sqlite3.connect(data)) as db:
        verify(db.execute("PRAGMA journal_mode=" + mode).fetchone()[0] == mode, "Fixture journal mode unavailable")
        item = db.execute("SELECT id FROM inventory WHERE scope='east' AND units >= 4 ORDER BY id LIMIT 1").fetchone()[0]
    inode = data.stat().st_ino
    origin = json.loads((old / "manifest.json").read_bytes())
    route = "/v1/projects/" + origin["project_id"] + "/operations/reserve_book"
    config = work / "grants.json"
    bearer = secrets.token_urlsafe(32)
    replace_grants(config, {"regular_buyer": {"token": bearer, "scope": "east"}})
    stale, backup, later = (work / (name + ".sqlite") for name in ("stale", "a-to-b", "b-to-c"))
    upgrade = command(old, new, data, backup)
    def opening(gateway):
        return execute(gateway.base, route, bearer, item, 1, "first-purchase")

    with fpm_catalog_app(args.fpm, args.nginx, old, config, work / "gateway-a", inventory_db=data) as gateway:
        original = opening(gateway)
        first_id = completed(original, item)
        early = ledger(data)
        limited_backup = work / "file-size-limit.sqlite"
        # Keep the normal WAL index open so this cap reaches publication of the
        # rollback file rather than preventing creation of the 32 KiB shared-memory page.
        with closing(readonly(data)) as reader:
            reader.execute("SELECT dataset_id FROM meta").fetchall()
            limited = subprocess.run([sys.executable, "-B", __file__, "--file-limit",
                                      *command(old, new, data, limited_backup)], capture_output=True, env=clean_env(), timeout=15)
        verify(limited.returncode == 1 and json.loads(limited.stderr)["error"]["code"] == "backup_unavailable"
               and not limited_backup.exists() and not list(work.glob(".inventory-migration-*"))
               and ledger(data) == early and opening(gateway) == original,
               "A failed backup left a publication, a changed ledger, or an unavailable source")
        markers = work / "cut-before-publication"
        with operator_process(command(old, new, data, stale), data, markers, ("staged",)) as proc:
            reached(proc, markers / "staged")
            candidates = list(work.glob(".inventory-migration-*"))
            verify(len(candidates) == 1 and stat.S_IMODE(candidates[0].stat().st_mode) == 0o400
                   and not stale.exists(), "An unpublished snapshot became the rollback file")
            cut(proc)
        private_stage_left = candidates[0].is_file()
        verify(ledger(data) == early and not stale.exists(), "Killing an unpublished writer altered live state")
        abort_before_commit(command(old, new, data, stale), data, work / "cut-early")
        verify(ledger(data) == ledger(stale) == early and first_id == early[3][0][0],
               "Uncommitted format change survived SIGKILL")
        second = execute(gateway.base, route, bearer, item, 1, "sold-after-interruption")
        completed(second, item)
        sold = ledger(data)
        old_sha = sha(stale)
        verify(run_operator(command(old, new, data, stale), False) == "backup_unavailable",
               "Stale pre-upgrade snapshot was refused for the wrong reason")
        verify(ledger(data) == sold and sha(stale) == old_sha and ledger(stale) == early,
               "Retry reused a snapshot predating an intervening sale")
        abort_before_commit(upgrade, data, work / "cut-current")
        verify(ledger(data) == ledger(backup) == sold, "Published rollback snapshot cannot recover current stock")
        verify(stat.S_IMODE(backup.stat().st_mode) == 0o400, "Rollback snapshot was not sealed")
        expected_backup = sha(backup)
        markers = work / "first"
        with operator_process(upgrade, data, markers, ("locked", "reply")) as proc:
            reached(proc, markers / "locked")
            queue_requests(gateway, data, route, bearer, item, lambda: proc.send_signal(signal.SIGCONT))
            reached(proc, markers / "reply")
            active = ledger(data)
            verify(active[:2] == (2, dataset[0]) and active[2:] == sold[2:] and data.stat().st_ino == inode,
                   "Committed target differs from the last authoritative ledger")
            cut(proc)
        with closing(Api(gateway.base)) as client:
            client.call("GET", "/healthz", expect=(503,))
    replay = run_operator(upgrade, True)
    verify(replay["status"] == "already_applied" and replay["backup_sha256"] == expected_backup,
           "Operator could not recover the committed migration receipt")
    verify(ledger(data) == active and sha(backup) == expected_backup, "Replayed migration changed data or backup")
    forward = command(new, final, data, later)
    losing = command(new, competitor, data, work / "competitor.sqlite")
    with fpm_catalog_app(args.fpm, args.nginx, new, config, work / "gateway-b", inventory_db=data) as gateway:
        verify(opening(gateway) == original, "Migrated service lost its first receipt")
        third = execute(gateway.base, route, bearer, item, 1, "after-first-upgrade")
        completed(third, item)
        newer = ledger(data)
        run_operator(upgrade, True)
        verify(ledger(data) == newer and sha(backup) == expected_backup,
               "Replayed first migration reverted a new target purchase")
        markers = work / "second"
        with operator_process(forward, data, markers, ("locked",)) as winner:
            reached(winner, markers / "locked")
            with operator_process(losing, data) as loser:
                wait_for(lambda: database_worker([loser.pid], data), "Competing operator did not open the ledger", 3)
                queue_requests(gateway, data, route, bearer, item, lambda: winner.send_signal(signal.SIGCONT))
                winout, winerr = winner.communicate(timeout=15)
                verify(winner.returncode == 0 and json.loads(winout), "Intended successor did not commit: "
                       + winerr[:180].decode(errors="replace"))
                loser.communicate(timeout=15)
                verify(loser.returncode != 0, "Two competing successors committed")
    end = ledger(data)
    verify(end[:2] == (2, dataset[1]) and end[2:] == newer[2:] and ledger(later) == newer and
           sha(backup) == expected_backup and data.stat().st_ino == inode, "Successor branch or snapshot diverged")
    run_operator(upgrade, False)
    with fpm_catalog_app(args.fpm, args.nginx, final, config, work / "gateway-c", inventory_db=data) as gateway:
        verify(opening(gateway) == original and execute(gateway.base, route, bearer, item, 1, "after-first-upgrade") == third,
               "Restarted successor could not resolve historical receipts")
        fourth = execute(gateway.base, route, bearer, item, 1, "after-second-upgrade")
        completed(fourth, item)
        run_operator(forward, True)
        verify(execute(gateway.base, route, bearer, item, 1, "after-second-upgrade") == fourth, "Retry diverged")
    closing_state = ledger(data)
    verify(len(closing_state[3]) == len(closing_state[4]) == 4 and closing_state[2][item] == early[2][item] - 3
           and all(r[3:5] == ("regular_buyer", "east") for r in closing_state[3]), "Final reconciliation failed")
    verify(all(not list((app / "bin").rglob("*.pyc")) for app in releases), "Operator modified the release")
    return {"journal_mode": mode, "interrupted_before_backup_publication": 1, "private_unpublished_stage_after_kill": private_stage_left,
            "interrupted_before_commit": 2,
            "committed_response_lost": 1, "published_rollback_mode": "0400", "release_bytecode_files": 0,
            "backup_failure_file_limit_bytes": 8192, "backup_failure_code": "backup_unavailable",
            "source_receipt_replayed_after_backup_failure": True,
            "two_fpm_workers_observed_sleeping_on_each_migration": True,
            "old_backup_refused_after_intervening_sale": True, "current_backup_reused_without_overwrite": True,
            "queued_legacy_fresh_and_replay_http": [503, 503], "queued_v2_fresh_and_replay_http": [503, 503],
            "competing_successors": 2, "successful_successors": 1, "unchanged_live_inode": True,
            "old_runtime_health_after_commit_http": 503, "retained_migration_snapshots_verified": 2, "superseded_rollback_verified": True,
            "original_receipt_replayed_on_b_and_c": True, "committed_purchases": 4,
            "final_reservations": len(closing_state[3]), "final_receipts": len(closing_state[4]),
            "opening_item_units": early[2][item] + 1, "closing_item_units": closing_state[2][item]}


def write_lock_taken(file):
    with closing(sqlite3.connect(file, isolation_level=None, timeout=0)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if (error.sqlite_errorcode & 255) == sqlite3.SQLITE_BUSY:
                return True
            raise
        db.rollback()
        return False


def drain_legacy_sale(args, old, new, work):
    work.mkdir(mode=0o700)
    state, backup, grants = (work / name for name in ("live.sqlite", "old.sqlite", "grants.json"))
    init(args.php, old, state)
    original = ledger(state)
    with closing(readonly(state)) as db:
        item = db.execute("SELECT id FROM inventory WHERE scope='east' AND units >= 1 ORDER BY id LIMIT 1").fetchone()[0]
    bearer = secrets.token_urlsafe(32)
    replace_grants(grants, {"buyer": {"scope": "east", "token": bearer}})
    project = json.loads((old / "manifest.json").read_bytes())["project_id"]
    route, key = f"/v1/projects/{project}/operations/reserve_book", "last-native-runtime-sale"
    with fpm_catalog_app(args.fpm, args.nginx, old, grants, work / "queued", inventory_db=state) as gateway:
        # In DELETE mode a reader lets the real FPM writer take RESERVED and execute
        # its statements, then holds COMMIT until the reader releases its SHARED lock.
        with ThreadPoolExecutor(1) as pool, closing(readonly(state)) as reader:
            verify(reader.execute("PRAGMA journal_mode").fetchone() == ("delete",), "Expected rollback journal")
            reader.execute("BEGIN")
            reader.execute("SELECT dataset_id FROM meta").fetchall()
            sale = pool.submit(drop_committed_response, gateway.base, bearer, route, {"book": item, "qty": 1}, key)
            try:
                wait_for(lambda: database_worker(gateway.workers(), state) and write_lock_taken(state),
                         "Previously admitted FPM sale did not acquire the writer lock")
                with operator_process(command(old, new, state, backup), state) as operator:
                    wait_for(lambda: database_worker([operator.pid], state), "Migrator never opened the busy ledger")
                    verify(not sale.done() and operator.poll() is None and not backup.exists(),
                           "The pending migration obtained a pre-sale snapshot")
                    reader.rollback()
                    transferred = (200, sale.result(timeout=9))
                    output, _ = operator.communicate(timeout=15)
                    verify(operator.returncode == 0 and json.loads(output)["status"] == "migrated",
                           "Migration failed after the old writer drained")
            finally:
                reader.rollback()
    reservation = completed(transferred, item)
    recovered, snapshot = ledger(state), ledger(backup)
    verify(snapshot[:2] == original[:2] and recovered[2:] == snapshot[2:] and recovered[2][item] == original[2][item]-1
           and len(recovered[4]) == 1 and recovered[4][0] == (reservation, item, 1, "buyer", "east", key),
           "Migration omitted the in-flight sale from its backup or current ledger")
    with fpm_catalog_app(args.fpm, args.nginx, new, grants, work / "restarted", inventory_db=state) as gateway:
        verify(execute(gateway.base, route, bearer, item, 1, key) == transferred and ledger(state) == recovered,
               "Buyer could not resolve the lost original response on the new release")
    return {"legacy_writer_lock_observed": True, "migration_opened_while_sale_pending": True,
            "legacy_response_dropped": True, "backup_contains_committed_sale": True,
            "new_gateway_replayed_original_receipt": True, "reservations": 1, "receipts": 1}


def run(args):
    if os.geteuid() == 0 or not Path("/proc/self/fd").is_dir():
        raise ValueError("Use an unprivileged Linux account with procfs")
    sample = args.example.resolve(strict=True)
    verify(sha(sample / "inventory.php") == PREVIOUS_RUNTIME, "Use the prior ce124b2 guarded inventory release")
    with tempfile.TemporaryDirectory(prefix="nx-ledger-cut-") as tmp:
        work = Path(tmp)
        apps = [work / name for name in ("old", "next", "successor", "competing")]
        shutil.copytree(sample, apps[0])
        ids = [sibling(sample, folder) for folder in apps[1:]]
        for index, app in enumerate(apps[:3]):
            installation = install_laravel(args.php, args.composer, app, work / ("composer" + str(index)), inventory=True)
        modes = ("delete", "wal") if args.journal_mode == "both" else (args.journal_mode,)
        campaigns = [exercise(args, apps, ids, work / mode, mode) for mode in modes]
        drained = drain_legacy_sale(args, apps[0], apps[1], work / "drain")
        return {"status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
                "in_flight_legacy_commit": drained, "fixture": "previous guarded export and compatible local successor seeds with independent dataset IDs",
                "previous_runtime_sha256": PREVIOUS_RUNTIME, "reference_seed_sha256": sha(sample / "seed.sqlite"),
                "migration_cli_sha256": sha(apps[1] / "bin/migrate-inventory.py"),
                "installed_assets_sha256": {name: sha(apps[1] / name)
                                            for name in ("bin/migrate-inventory.py", "bin/ledger_backup.py",
                                                         "bin/ledger_verify.py", "bin/inventory-schema-v1.sql", "inventory.php")},
                "framework": installation["framework"], "campaigns": campaigns}


if __name__ == "__main__":
    if sys.argv[1:2] == ["--file-limit"]:
        resource.setrlimit(resource.RLIMIT_FSIZE, (8192, 8192))
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        os.execv(sys.executable, [sys.executable, *sys.argv[2:]])
    elif sys.argv[1:2] == ["--trace"]:
        traced_operator(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], sys.argv[5:])
    else:
        cli = argparse.ArgumentParser(description=__doc__)
        for name in ("php", "composer", "nginx", "fpm"):
            cli.add_argument("--" + name, type=executable, required=True)
        cli.add_argument("--example", type=Path, required=True)
        cli.add_argument("--journal-mode", choices=("delete", "wal", "both"), default="both")
        cli.add_argument("--output", type=Path)
        options = cli.parse_args()
        signal.signal(signal.SIGTERM, interrupt)
        raw = json.dumps(run(options), indent=2) + "\n"
        if options.output:
            options.output.write_text(raw, encoding="utf-8")
        print(raw, end="")
