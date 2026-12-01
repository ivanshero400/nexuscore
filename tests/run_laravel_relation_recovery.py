#!/usr/bin/env python3
"""Race parent deletion with child writes, then recover a generated Laravel publisher database."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
from uuid import uuid4

from php_catalog_fixture import install_laravel, new_keys, php_version
from releases import verify
from run_database_recovery import executable, interrupt
from run_laravel_project_isolation import export_project, gateway, make_db, request, status_is
from run_standalone_catalog import private_json

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "sdk/standalone/examples/publisher-relations.json"
ROLES = ("catalog", "east", "west")


def conflict(result):
    denied = status_is(result, (409,))
    verify(denied["error"]["code"] == "constraint_conflict", "Expected a relationship constraint conflict")


def view(base, keys, path):
    def get(role, resource):
        return status_is(request(base, keys[role], "GET", path + resource + "?limit=200"), (200,))
    return {"publishers": get("catalog", "publishers"), "east": get("east", "books"), "west": get("west", "books")}


def sql_state(db):
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        verify(not violations, "SQLite reports orphaned records")
        constraints = conn.execute('PRAGMA foreign_key_list("r_books")').fetchall()
        verify({(row[3], row[2], row[4]) for row in constraints} ==
               {("publisher_id", "r_publishers", "id"), ("distributor_id", "r_publishers", "id")},
               "The generated or restored schema is missing a declared relationship")
        return {table: conn.execute("SELECT * FROM " + table + " ORDER BY 1").fetchall()
                for table in ("nexus_project", "r_books", "r_publishers")}


def backup(source, target):
    target.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as live, \
            closing(sqlite3.connect(target)) as out:
        live.backup(out)
        verify(out.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite backup integrity check failed")


def race_pair(pool, delete_call, write_call):
    gate = Barrier(2)
    def call(arguments):
        gate.wait(timeout=5)
        return request(*arguments)
    deletion = pool.submit(call, delete_call)
    write = pool.submit(call, write_call)
    return deletion.result(timeout=12), write.result(timeout=12)


def contend(first, second, keys, path, rounds):
    publishers, books = path + "publishers", path + "books"
    def create_parent(name):
        return status_is(request(first, keys["catalog"], "POST", publishers, {"name": name}), (200,))
    anchor = create_parent("Permanent publisher")
    saved = {"publishers": [anchor], "east": [], "west": []}
    counts = {method: {"parent_deleted": 0, "child_write_committed": 0} for method in ("POST", "PATCH")}
    with ThreadPoolExecutor(max_workers=2) as pool:
        for index in range(rounds):
            for method in counts:
                role = "east" if (index + (method == "PATCH")) % 2 == 0 else "west"
                parent = create_parent(f"Race {index} {method}")
                title = f"Title {index} {method}"
                row = None
                if method == "PATCH":
                    row = status_is(request(first, keys[role], "POST", books,
                                            {"title": title, "publisher_id": anchor["id"]}), (200,))
                    write_path = books + "/" + row["id"]
                    body = {"distributor_id": parent["id"]}
                else:
                    write_path = books
                    body = {"title": title, "publisher_id": parent["id"]}
                delete_base, write_base = (first, second) if index % 2 == 0 else (second, first)
                deleted, written = race_pair(pool, (delete_base, keys["catalog"], "DELETE", publishers + "/" + parent["id"]),
                                             (write_base, keys[role], method, write_path, body))
                if deleted[0] == 200:
                    conflict(written)
                    verify(deleted[1] == {"id": parent["id"]}, "Delete committed for a different publisher")
                    counts[method]["parent_deleted"] += 1
                else:
                    conflict(deleted)
                    result = status_is(written, (200,))
                    expected = {"id": row["id"] if row else result["id"], "title": title,
                                "publisher_id": anchor["id"] if row else parent["id"],
                                "distributor_id": parent["id"] if row else None}
                    verify(result == expected, "Child write committed unexpected identifiers or fields")
                    saved["publishers"].append(parent)
                    row = result
                    counts[method]["child_write_committed"] += 1
                if row is not None:
                    saved[role].append(row)
    # Include a referenced parent in every run, independent of race scheduling.
    permanent = status_is(request(first, keys["east"], "POST", books,
                                  {"title": "Preserved on restore", "publisher_id": anchor["id"]}), (200,))
    saved["east"].append(permanent)
    expected = {key: sorted(rows, key=lambda row: row["id"]) for key, rows in saved.items()}
    verify(view(first, keys, path) == view(second, keys, path) == expected,
           "Committed rows do not match the serial outcomes observed over HTTP")
    return counts, anchor["id"], expected


def run(args, work):
    verify(os.environ.get("COMPOSER_DISABLE_NETWORK") == "1" and os.environ.get("COMPOSER_CACHE_DIR"),
           "Use a populated private Composer cache and disable network access")
    app = work / "laravel"
    export_project(args, json.loads(SPEC.read_bytes()), app)
    manifest = json.loads((app / "manifest.json").read_bytes())
    digests = {name: hashlib.sha256((app / name).read_bytes()).hexdigest()
               for name in ("project.php", "database/migrations/001_initial.sql", "bin/init-project.php",
                            "app/Http/Controllers/ProjectController.php")}
    verify(digests["database/migrations/001_initial.sql"] == manifest["migration_sha256"],
           "The generated migration differs from the frozen export manifest")
    framework = install_laravel(args.php, args.composer, app, work / "composer-home", project=True)
    live, snapshot, restored = (work / filename for filename in ("live.sqlite", "backup.sqlite", "restored.sqlite"))
    grants, recovered_grants = work / "live-roles.json", work / "restored-roles.json"
    keys, fresh = new_keys(ROLES), new_keys(ROLES)
    private_json(grants, keys)
    private_json(recovered_grants, fresh)
    make_db(args.php, app, live)
    path = "/v1/projects/" + manifest["project_id"] + "/data/"
    with gateway(args.php, app, live, grants) as (first, pid1), gateway(args.php, app, live, grants) as (second, pid2):
        verify(pid1 != pid2, "The two contenders require separate PHP processes")
        counts, anchor, expected = contend(first, second, keys, path, args.rounds)
    original = sql_state(live)

    with gateway(args.php, app, live, grants) as (restarted, _):
        verify(view(restarted, keys, path) == expected, "Stop and restart changed committed rows")
        backup(live, snapshot)
        marker = status_is(request(restarted, keys["catalog"], "POST", path + "publishers", {"name": "After backup"}), (200,))
    verify(original == sql_state(snapshot) and original != sql_state(live), "Backup did not capture the expected recovery point")
    backup(snapshot, restored)
    verify(original == sql_state(restored), "Restored metadata, records or relationships differ from the backup")
    with gateway(args.php, app, restored, recovered_grants) as (base, _):
        verify(view(base, fresh, path) == expected, "Restored HTTP state differs under new credentials")
        for role in ROLES:
            resource = "publishers" if role == "catalog" else "books"
            status_is(request(base, keys[role], "GET", path + resource), (403,))
        status_is(request(base, fresh["catalog"], "GET", path + "publishers/" + marker["id"]), (404,))
        conflict(request(base, fresh["catalog"], "DELETE", path + "publishers/" + anchor))
        conflict(request(base, fresh["east"], "POST", path + "books",
                         {"title": "Missing publisher", "publisher_id": str(uuid4())}))
        child = expected["east"][0]["id"]
        conflict(request(base, fresh["east"], "PATCH", path + "books/" + child, {"distributor_id": str(uuid4())}))
        verify(view(base, fresh, path) == expected and sql_state(restored) == original,
               "A refused relationship write changed the restore")
    return {"status": "passed", "core_sha256": hashlib.sha256(Path(args.core).read_bytes()).hexdigest(),
            "definition_digest": manifest["definition_digest"], "generated_file_sha256": digests,
            "framework": framework, "php": php_version(args.php),
            "http_workers": 2, "concurrent_pairs_per_method": args.rounds, "serial_outcomes": counts,
            "rows_checked_by_scope": {key: len(rows) for key, rows in expected.items()},
            "identical_after_restart": True, "exact_snapshot_restored": True, "post_backup_parent_absent": True,
            "restored_foreign_key_violations": 0, "restored_declared_foreign_keys": 2, "old_grants_refused": len(keys),
            "restored_constraint_conflicts": ["delete_referenced_parent", "create_orphan", "patch_optional_orphan"],
            "backup_method": "SQLite backup API; new independent file and grants",
            "scope": "Two localhost PHP CLI HTTP servers, one generated Laravel project and disposable SQLite databases"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "php", "composer"):
        parser.add_argument("--" + name, type=executable, required=True)
    parser.add_argument("--rounds", type=int, default=12, help="Paired writes per verb (1-48)")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not 1 <= args.rounds <= 48:
        parser.error("--rounds must be 1 to 48")
    signal.signal(signal.SIGTERM, interrupt)
    with TemporaryDirectory(prefix="nx-laravel-relations-") as tmp:
        report = run(args, Path(tmp))
    report["completed_utc"] = datetime.now(timezone.utc).isoformat()
    encoded = json.dumps(report, indent=2) + "\n"
    if args.output:
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")
