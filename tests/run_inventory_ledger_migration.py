#!/usr/bin/env python3
"""Upgrade an independently serving Laravel inventory ledger twice and replay purchases across releases."""

import argparse
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import secrets
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from zipfile import ZipFile

from local_client import Api, Project
from lost_response import drop_committed_response
from php_catalog_fixture import install_laravel
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_laravel_inventory import completed, denied, execute, init, replace_grants, ROOT, SPEC, WORKFLOW
from run_php_fpm_catalog import fpm_catalog_app
from run_queue_recovery import local_docker
from run_standalone_catalog import private_json
from run_standalone_flask import clean_env, inspect_bundle
from run_standalone_php_catalog import publish_example


# SHA-256 of the sorted path-to-hash map for non-test files in the two SDK directories at ce124b2.
PREVIOUS_SDK_DIGEST = "0836d762d8db451f7560408ad63678e7e7f9c54348355c36f7792a246d75c928"
OPENING = {"east": 42, "west": 65}


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def previous_exporter(previous, work, *, expected_digest=PREVIOUS_SDK_DIGEST):
    """Materialize the SDK from a source ZIP or source directory and verify it before execution."""
    root = work / "previous-source"
    root.mkdir(mode=0o700)
    hashes = {}

    def selected(rel):
        return rel.parts[:2] in (("sdk", "python"), ("sdk", "standalone")) and not (
            {"tests", "__pycache__"} & set(rel.parts))

    def save(rel, content):
        verify(".." not in rel.parts and not rel.is_absolute() and str(rel) not in hashes, "Invalid previous SDK path")
        target = root.joinpath(*rel.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(content)
        hashes[str(rel)] = hashlib.sha256(content).hexdigest()

    if previous.is_dir():
        for group in ("python", "standalone"):
            for file in (previous / "sdk" / group).rglob("*"):
                rel = PurePosixPath(file.relative_to(previous))
                if selected(rel) and file.is_file():
                    verify(not file.is_symlink() and file.stat().st_size <= 2 << 20, "Invalid previous SDK file")
                    save(rel, file.read_bytes())
    else:
        with ZipFile(previous) as archive:
            for member in archive.infolist():
                rel = PurePosixPath(*PurePosixPath(member.filename).parts[1:])
                if selected(rel) and not member.is_dir():
                    verify((member.create_system == 0 or stat.S_ISREG(member.external_attr >> 16))
                           and member.file_size <= 2 << 20
                           and len(hashes) < 40, "Invalid previous SDK archive")
                    save(rel, archive.read(member))
    encoded = json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()
    verify(hashlib.sha256(encoded).hexdigest() == expected_digest, "Supply the expected previous source release")
    return root / "sdk/standalone/export_inventory.py"


def capture_releases(core, previous, work, bundles, opening, *, swapped=None):
    """Export one independently scoped dataset per bundle while the same native acquisition remains active."""
    verify(len(bundles) >= 2 and set(opening) == {"east", "west"}, "Expected two seller scopes and multiple releases")
    original = previous_exporter(previous, work)
    current = ROOT / "sdk/standalone/export_inventory.py"
    with private_database_core(core) as source, ExitStack() as clients:
        project = Project(source.base, source.admin, "ledger-migration")
        clients.callback(project.editor.close)
        clients.callback(project.deploy.close)
        project.provision(json.loads(SPEC.read_bytes()))
        schema = project.editor.call("POST", project.path + "/freeze", {})
        title = "private-fixture-" + secrets.token_hex(12)
        ids = {scope: project.editor.call("POST", project.data("books"), {"shop": scope, "title": title,
                                                                           "available": units})["id"]
               for scope, units in opening.items()}
        scopes = {scope: clients.enter_context(closing(project.issue("role:" + scope))).token for scope in opening}
        source_keys = work / "native-grants.json"
        private_json(source_keys, scopes)
        project_id = project.path.rsplit("/", 1)[1]
        keys = [project.editor.token, project.deploy.token, source.admin, title, *scopes.values()]
        captures = []
        files = []
        generation, fence_id = None, None
        selection = [(out, source_keys) for out in bundles]
        if swapped is not None:
            swapped_keys = work / "reassigned-native-grants.json"
            private_json(swapped_keys, {"east": scopes["west"], "west": scopes["east"]})
            selection.append((swapped, swapped_keys))
        for i, (out, grants_file) in enumerate(selection):
            flags = ["--acquire-fence"] if i == 0 else ["--fence-generation", str(generation), "--fence-id", fence_id]
            subprocess.run([sys.executable, "-B", original if i == 0 else current, "--url", source.base,
                            "--project-id", project_id, "--workflow", WORKFLOW, "--sources-file", grants_file,
                            "--out", out, *flags], env={**clean_env(), "NEXUS_PROJECT_KEY": project.editor.token},
                           cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True, timeout=45)
            state = project.editor.call("GET", project.path + "/write-fence")
            if i == 0:
                generation, fence_id = state["generation"], state["fence_id"]
            capture = json.loads((out / "handoff.json").read_bytes())
            verify(state["active"] is True and capture == {
                "format": "nexuscore.inventory-handoff.v1", "project_id": project_id,
                "definition_version": schema["version"], "definition_digest": schema["digest"],
                "generation": generation, "fence_id": fence_id, "dataset_id": capture["dataset_id"],
                "seed_sha256": sha(out / "seed.sqlite"),
            } and (state["generation"], state["fence_id"]) == (generation, fence_id),
                   "Capture no longer belongs to the selected held source")
            with closing(sqlite3.connect((out / "seed.sqlite").resolve().as_uri() + "?mode=ro", uri=True)) as seed:
                expected_rows = {(ids["east"], "east", opening["east"]), (ids["west"], "west", opening["west"])}
                if out == swapped:
                    expected_rows = {(ids["west"], "east", opening["west"]), (ids["east"], "west", opening["east"])}
                verify(set(seed.execute("SELECT id,scope,units FROM inventory")) == expected_rows and
                       seed.execute("SELECT dataset_id FROM meta").fetchall() == [(capture["dataset_id"],)] and
                       seed.execute("SELECT count(*) FROM reservations").fetchone() == (0,) and
                       seed.execute("SELECT count(*) FROM receipts").fetchone() == (0,),
                       "Exported item scope, opening inventory, ledger identity or purchase count differs")
            captures.append(capture)
            files.append(inspect_bundle(out, keys, entrypoint="public/index.php"))
        source_keys.unlink()
        if swapped is not None:
            swapped_keys.unlink()
        verify(len({r["dataset_id"] for r in captures}) == len(selection), "Expected independently generated releases")
        route = project.path + "/operations/" + WORKFLOW
    remaining = subprocess.check_output([*local_docker(), "ps", "--all", "--quiet", "--filter", "id=" + source.container],
                                        timeout=15).strip()
    verify(source.process.poll() is not None and not remaining, "Native source was not removed before detached migration")
    return ids, route, {"capture_receipt": captures[1], "source_final_and_seed_units": opening,
                        "generated_files_sha256": files[1], "previous_generated_files_sha256": files[0],
                        "previous_capture_receipt": captures[0], "previous_runtime_sha256": files[0]["inventory.php"],
                        "previous_sdk_sha256": PREVIOUS_SDK_DIGEST, "source_database_removed": True,
                        "export_dataset_count": len(bundles)}


def read_manifest(path):
    return json.loads((path / "manifest.json").read_bytes())


def migrate(target, old, live, backup, *, plan=False, allow_manual_source=False, expected):
    args = [sys.executable, "-B", target / "bin/migrate-inventory.py", "--from-release", old,
            "--database", live, "--backup", backup]
    if allow_manual_source:
        args.append("--allow-manual-source")
    if plan:
        args.append("--plan")
    start = time.monotonic()
    p = subprocess.run(args, cwd=target, env=clean_env(), stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    duration = round((time.monotonic() - start) * 1000, 3)
    if expected == "refused":
        verify(p.returncode != 0, "An incompatible or stale migration succeeded")
        error = json.loads(p.stderr)["error"]
        verify(isinstance(error["code"], str) and error["code"], "Expected a structured migration refusal")
        return {"error": error["code"]}
    if p.returncode:
        try:
            code = json.loads(p.stderr)["error"]["code"]
        except (ValueError, KeyError, TypeError):
            code = "unexpected_output"
        raise AssertionError(f"Migration expecting {expected} exited {p.returncode} ({code})")
    report = json.loads(p.stdout)
    verify(report["status"] == expected and report["source_dataset"] == read_manifest(old)["dataset_id"]
           and report["target_dataset"] == read_manifest(target)["dataset_id"], "Wrong migration receipt")
    return {**report, "observed_elapsed_ms": duration}


def observe_sale(base, route, principal, scope, bearer, item, qty, key, *, lose_response=False):
    if lose_response:
        result = 200, drop_committed_response(base, bearer, route, {"book": item, "qty": qty}, key)
    else:
        result = execute(base, route, bearer, item, qty, key)
    ident = completed(result, item)
    return {"id": ident, "item": item, "quantity": qty, "principal": principal, "scope": scope, "key": key}


def replay(base, route, bearer, sale):
    result = execute(base, route, bearer, sale["item"], sale["quantity"], sale["key"])
    verify(completed(result, sale["item"]) == sale["id"], "Receipt changed across credential, release or process boundary")


def check_ledger(file, dataset, version, items, sales):
    balances = dict(OPENING)
    for sale in sales:
        balances[sale["scope"]] -= sale["quantity"]
    with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        verify(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
               and not db.execute("PRAGMA foreign_key_check").fetchall(), "Ledger or backup failed integrity checks")
        verify(db.execute("PRAGMA user_version").fetchone() == (version,) and
               db.execute("SELECT dataset_id FROM meta").fetchall() == [(dataset,)], "Unexpected ledger identity")
        inventory = db.execute("SELECT id, scope, units FROM inventory").fetchall()
        verify(set(inventory) == {(ident, scope, balances[scope]) for scope, ident in items.items()},
               "Stock differs from expected transaction history")
        reservations = db.execute("SELECT id, principal, scope, item_id, quantity FROM reservations").fetchall()
        expected = [(s["id"], s["principal"], s["scope"], s["item"], s["quantity"]) for s in sales]
        verify(sorted(reservations) == sorted(expected), "Reservation IDs, quantities or owners changed")
        table = "receipts" if version == 0 else "inventory_receipts_v2"
        rows = db.execute(f"SELECT reservation_id, principal, scope, item_id, quantity, idempotency_key FROM {table}")
        verify(sorted(rows) == sorted(row + (sale["key"],) for row, sale in zip(expected, sales)),
               "Idempotency keys or their exact purchase bindings changed")
    return balances


def run_detached(args, work, bundles, items, route, swapped):
    apps = []
    framework = {}
    for i, bundle in enumerate(bundles):
        app = work / ("app-" + str(i))
        shutil.copytree(bundle, app)
        framework = install_laravel(args.php, args.composer, app, work / "composer", inventory=True)
        verify(framework["composer_network_disabled"], "Use the local Composer cache with COMPOSER_DISABLE_NETWORK=1")
        apps.append(app)
    old, first, second = apps
    original_id, first_id, second_id = [read_manifest(app)["dataset_id"] for app in apps]
    private = work / "state"
    backups = work / "backups"
    private.mkdir(mode=0o700)
    backups.mkdir(mode=0o700)
    live = private / "selling.sqlite"
    first_backup = backups / "source.sqlite"
    second_backup = backups / "successor.sqlite"
    grants = {alias: {"scope": scope, "token": secrets.token_urlsafe(32)}
              for alias, scope in (("alice", "east"), ("bob", "west"))}
    alice, bob = grants["alice"]["token"], grants["bob"]["token"]
    grants_file = private / "grants.json"
    private_json(grants_file, grants)
    init(args.php, old, live)
    identity = live.stat()
    sales = []
    with fpm_catalog_app(args.fpm, args.nginx, old, grants_file, work / "gw-a", inventory_db=live) as a:
        # Two independent principals can use the same key without merging purchases.
        for alias, scope, token, qty in (("alice", "east", alice, 3), ("bob", "west", bob, 2)):
            sales.append(observe_sale(a.base, route, alias, scope, token, items[scope], qty, "checkout-17"))
        sales.append(observe_sale(a.base, route, "alice", "east", alice, items["east"], 4,
                                  "checkout-response-lost", lose_response=True))
        before = check_ledger(live, original_id, 0, items, sales)
        wrong_backup = backups / "unsafe-owner-change.sqlite"
        reassigned = migrate(swapped, old, live, wrong_backup, expected="refused")
        verify(reassigned["error"] == "invalid_release" and not wrong_backup.exists(),
               "The operator command did not refuse the actual ownership change before publishing")
        check_ledger(live, original_id, 0, items, sales)
        plan = migrate(first, old, live, first_backup, plan=True, expected="planned")
        verify(not first_backup.exists() and (plan["sequence"], plan["ledger_version"], plan["items"],
               plan["reservations"], plan["receipts"]) == (1, 1, len(items), len(sales), len(sales)),
               "Planning published a backup or reported the wrong source ledger")
        check_ledger(live, original_id, 0, items, sales)
        migrated = migrate(first, old, live, first_backup, expected="migrated")
        verify(first_backup.is_file() and stat.S_IMODE(first_backup.stat().st_mode) == 0o400
               and migrated["backup_sha256"] == sha(first_backup), "First retained backup differs from receipt")
        verify((migrated["sequence"], migrated["ledger_version"]) == (1, 2), "Wrong first migration generation")
        check_ledger(first_backup, original_id, 0, items, sales)
        check_ledger(live, first_id, 2, items, sales)
        denied(execute(a.base, route, alice, items["east"], 1, "retired-writer"), 503, "inventory_unavailable")
        with closing(Api(a.base)) as health:
            health.call("GET", "/healthz", expect=(503,))
    original_sales = list(sales)
    rotated = secrets.token_urlsafe(32)
    replace_grants(grants_file, {**grants, "alice": {"scope": "east", "token": rotated}})
    with fpm_catalog_app(args.fpm, args.nginx, first, grants_file, work / "gw-b", inventory_db=live) as b:
        for sale in sales:
            replay(b.base, route, rotated if sale["principal"] == "alice" else bob, sale)
        denied(execute(b.base, route, alice, items["east"], 3, "checkout-17"), 403, "forbidden")
        denied(execute(b.base, route, rotated, items["east"], 1, "checkout-17"), 409, "idempotency_conflict")
        denied(execute(b.base, route, bob, items["east"], 1, "foreign-stock"), 409, "condition_failed")
        sales.append(observe_sale(b.base, route, "bob", "west", bob, items["west"], 5, "after-first-upgrade"))
        retry = migrate(first, old, live, first_backup, expected="already_applied")
        verify(retry["backup_sha256"] == migrated["backup_sha256"], "Migration retry replaced the source backup")
        check_ledger(live, first_id, 2, items, sales)

    with fpm_catalog_app(args.fpm, args.nginx, first, grants_file, work / "gw-b-restart", inventory_db=live) as b:
        replay(b.base, route, bob, sales[-1])
        continued = migrate(second, first, live, second_backup, expected="migrated")
        verify(continued["backup_sha256"] == sha(second_backup) and stat.S_IMODE(second_backup.stat().st_mode) == 0o400
               and (continued["sequence"], continued["ledger_version"]) == (2, 2),
               "Second migration generation or retained backup differs from receipt")
        check_ledger(second_backup, first_id, 2, items, sales)
        denied(execute(b.base, route, bob, items["west"], 1, "retired-successor"), 503, "inventory_unavailable")
    with fpm_catalog_app(args.fpm, args.nginx, second, grants_file, work / "gw-c", inventory_db=live) as c:
        for sale in sales:
            replay(c.base, route, rotated if sale["principal"] == "alice" else bob, sale)
        sales.append(observe_sale(c.base, route, "alice", "east", rotated, items["east"], 1, "after-second-upgrade"))
        stale = migrate(first, old, live, first_backup, expected="refused")
        forbidden_backup = backups / "return-to-previous.sqlite"
        ancestor = migrate(first, second, live, forbidden_backup, expected="refused")
        verify(stale["error"] == ancestor["error"] == "ledger_conflict" and not forbidden_backup.exists(),
               "Expected stale and ancestor conflicts without a new backup")
        replay(c.base, route, rotated, sales[-1])
        final = check_ledger(live, second_id, 2, items, sales)
    verify((live.stat().st_dev, live.stat().st_ino) == (identity.st_dev, identity.st_ino),
           "A migration replaced the authoritative database")
    check_ledger(first_backup, original_id, 0, items, original_sales)
    verify(sha(first_backup) == migrated["backup_sha256"] and sha(second_backup) == continued["backup_sha256"],
           "Sales on the current ledger modified a retained backup")
    verify(len({s["id"] for s in sales}) == len(sales), "Two sales unexpectedly share an ID")
    # All live gateways have stopped. Recover the as-of-backup state under the
    # old release at a fresh path. Use the current authority for its principals.
    recovered = private / "restore-a.sqlite"
    with first_backup.open("rb") as source, os.fdopen(os.open(recovered, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as out:
        shutil.copyfileobj(source, out)
        out.flush()
        os.fsync(out.fileno())
    verify(stat.S_IMODE(recovered.stat().st_mode) == 0o600 and not recovered.samefile(first_backup)
           and not recovered.samefile(live) and sha(recovered) == migrated["backup_sha256"],
           "Restore did not create a separate byte-exact rollback copy")
    check_ledger(recovered, original_id, 0, items, original_sales)
    with fpm_catalog_app(args.fpm, args.nginx, old, grants_file, work / "gw-restore", inventory_db=recovered) as restored:
        for sale in original_sales:
            replay(restored.base, route, rotated if sale["principal"] == "alice" else bob, sale)
        denied(execute(restored.base, route, alice, items["east"], 3, "checkout-17"), 403, "forbidden")
        with closing(Api(restored.base)) as client:
            verify(client.call("GET", "/healthz") == {"status": "ok"}, "Restored predecessor is unhealthy")
    with closing(sqlite3.connect(recovered.as_uri() + "?mode=ro", uri=True)) as db:
        for sale in sales[len(original_sales):]:
            verify(db.execute("SELECT count(*) FROM receipts WHERE principal=? AND idempotency_key=?",
                              (sale["principal"], sale["key"])).fetchone() == (0,),
                   "Historical backup unexpectedly included a successor purchase")
    check_ledger(recovered, original_id, 0, items, original_sales)
    verify(sha(first_backup) == migrated["backup_sha256"], "Recovered service changed the retained backup")
    check_ledger(live, second_id, 2, items, sales)
    with fpm_catalog_app(args.fpm, args.nginx, second, grants_file, work / "gw-c-final", inventory_db=live) as current:
        replay(current.base, route, rotated, sales[-1])
    return {"framework": framework, "old_storage_user_version": 0, "new_storage_user_version": 2,
            "plan_elapsed_ms": plan["observed_elapsed_ms"], "first_migration_ms": migrated["observed_elapsed_ms"],
            "second_migration_ms": continued["observed_elapsed_ms"], "plan_created_no_backup": True,
            "balances_before_upgrade": before, "balances_after_both_upgrades_and_sales": final,
            "initial_reservations_and_exact_receipts": len(original_sales), "final_reservations_and_exact_receipts": len(sales),
            "same_key_distinct_principals": True, "lost_reply_replayed_with_rotated_grant": True,
            "invalidated_grant_http": 403, "cross_scope_http": 409, "original_receipt_conflict_http": 409,
            "retired_gateways_new_sale_http": [503, 503], "second_release_replay_after_fpm_restart": True,
            "trusted_backups_verified_read_only": 2, "operator_retry_after_sale": retry["status"],
            "reassigned_native_seller_scopes_error": reassigned["error"],
            "rollback_copy": {"private_restored_file_mode": "0600", "original_receipts_replayed_over_http": len(original_sales),
                              "later_purchases_absent": len(sales) - len(original_sales), "old_token_http": 403,
                              "current_receipt_replayed_after_retiring_restored_gateway": True,
                              "current_ledger_retained_all_sales": True},
            "stale_command_error": stale["error"], "ancestor_return_error": ancestor["error"], "same_live_inode": True}


def run(args):
    if os.geteuid() == 0:
        raise ValueError("Run as an unprivileged Linux user with PHP-FPM, Composer and Nginx")
    outputs = [p.resolve() for p in (args.previous_example_out, args.example_out) if p is not None]
    if len(outputs) != len(set(outputs)) or any(os.path.lexists(p) for p in outputs):
        raise ValueError("Choose distinct new directories for the verified releases")
    with tempfile.TemporaryDirectory(prefix="nx-ledger-") as tmp:
        work = Path(tmp)
        bundles = [work / ("release-" + name) for name in ("a", "b", "c")]
        swapped = work / "incompatible-seller-ownership"
        items, route, capture = capture_releases(args.core, args.previous_source, work, bundles, OPENING, swapped=swapped)
        detached = run_detached(args, work, bundles, items, route, swapped)
        for source, field in zip(bundles, ("previous_generated_files_sha256", "generated_files_sha256")):
            verify(capture[field] == inspect_bundle(source, [], entrypoint="public/index.php"),
                   "Installing or migrating changed an exported release")
        if args.previous_example_out:
            publish_example(bundles[0], args.previous_example_out)
        if args.example_out:
            publish_example(bundles[1], args.example_out)
    return {"status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(), "core_sha256": sha(Path(args.core)),
            **capture, "detached": detached}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for binary in ("core", "composer", "php", "nginx", "fpm"):
        cli.add_argument("--" + binary, type=executable, required=True)
    cli.add_argument("--previous-source", required=True, type=Path, help="ce124b2 source ZIP or its unpacked root")
    cli.add_argument("--previous-example-out", type=Path)
    cli.add_argument("--example-out", type=Path)
    cli.add_argument("--output", type=Path)
    opts = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    os.environ["COMPOSER_DISABLE_NETWORK"] = "1"
    result = json.dumps(run(opts), indent=2) + "\n"
    if opts.output:
        opts.output.write_text(result, encoding="utf-8")
    print(result, end="")
