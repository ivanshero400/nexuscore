#!/usr/bin/env python3
"""Recover a generated Laravel relationship-query page and verify its grant and installation boundaries."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
from tempfile import TemporaryDirectory

from php_catalog_fixture import install_laravel, new_keys
from releases import verify
from run_database_recovery import executable, interrupt
from run_laravel_inventory import replace_grants
from run_laravel_project_isolation import export_project, gateway, make_db, request, status_is
from run_laravel_relation_recovery import backup
from run_standalone_catalog import private_json


SPEC = Path(__file__).resolve().parents[1] / "sdk/standalone/examples/publisher-relations.json"
QUERY = {"resource": "books", "fields": ["title"], "include": [{"via": "publisher_id", "fields": ["name"]}], "limit": 2}


def page(base, path, grant, cursor=None):
    body = QUERY if cursor is None else {**QUERY, "cursor": cursor}
    return request(base, grant, "POST", path + "/query", body)


def items(titles, publisher):
    return [{"data": {"title": title}, "related": {"publisher_id": {"name": publisher}}} for title in titles]


def denied(reply, status, code):
    body = status_is(reply, (status,))
    verify(body["error"]["code"] == code and "items" not in body and "next_cursor" not in body,
           "Expected rejection without a partial page")


def run(args, work):
    app = work / "export"
    export_project(args, json.loads(SPEC.read_bytes()), app)
    manifest = json.loads((app / "manifest.json").read_bytes())
    framework = install_laravel(args.php, args.composer, app, work / "composer-home", project=True)
    path = "/v1/projects/" + manifest["project_id"]
    books, publishers = path + "/data/books", path + "/data/publishers"
    grants = work / "grants.json"
    keys = new_keys(("catalog", "east", "west"))
    private_json(grants, keys)
    live, copied, fresh = (work / name for name in ("live.sqlite", "restored.sqlite", "new.sqlite"))
    make_db(args.php, app, live)
    with gateway(args.php, app, live, grants) as (origin, _):
        publisher = status_is(request(origin, keys["catalog"], "POST", publishers, {"name": "Before"}), (200,))["id"]
        created = {}
        for title in ("Alpha", "Beta", "Gamma", "Delta", "Epsilon"):
            book = status_is(request(origin, keys["east"], "POST", books, {"title": title, "publisher_id": publisher}), (200,))
            created[book["id"]] = title
        order = [created[uid] for uid in sorted(created)]
        start = status_is(page(origin, path, keys["east"]), (200,))
        verify(start["items"] == items(order[:2], "Before"), "Wrong first page or leaked fields")
        cursor = start["next_cursor"]
        backup(live, copied)
        status_is(request(origin, keys["catalog"], "PATCH", publishers + "/" + publisher, {"name": "After"}), (200,))

    # Same datastore and grants, new HTTP process: each page reads current parent fields.
    with gateway(args.php, app, live, grants) as (origin, _):
        live_second = status_is(page(origin, path, keys["east"], cursor), (200,))
        verify(live_second["items"] == items(order[2:4], "After"), "Restart lost the cursor or read a stale parent")

    with gateway(args.php, app, copied, grants) as (origin, _):
        restored = status_is(page(origin, path, keys["east"], cursor), (200,))
        verify(restored["items"] == items(order[2:4], "Before"), "Backup did not restore the captured page")
        last = status_is(page(origin, path, keys["east"], restored["next_cursor"]), (200,))
        verify(last == {"items": items(order[4:], "Before")}, "Restore changed the last page")
        denied(page(origin, path, keys["west"], cursor), 400, "invalid_cursor")

        # Reassign the same secret to a different role, then issue fresh grants for the recovered service.
        swapped = {**keys, "west": keys["east"], "east": keys["west"]}
        replace_grants(grants, swapped)
        denied(page(origin, path, swapped["west"], cursor), 400, "invalid_cursor")
        verify(status_is(page(origin, path, swapped["west"]), (200,)) == {"items": []}, "Wrong scope after reassigning role")
        replacement = new_keys(("catalog", "east", "west"))
        replace_grants(grants, replacement)
        denied(page(origin, path, keys["east"], cursor), 403, "forbidden")
        denied(page(origin, path, replacement["east"], cursor), 400, "invalid_cursor")
        verify(status_is(page(origin, path, replacement["east"]), (200,))["items"] == start["items"],
               "Fresh reader could not restart pagination at the restored data")
    # Give the independent install the same manifest and temporary test grants. Its private paging key must differ.
    make_db(args.php, app, fresh)
    replace_grants(grants, keys)
    with gateway(args.php, app, fresh, grants) as (origin, _):
        denied(page(origin, path, keys["east"], cursor), 400, "invalid_cursor")
        verify(status_is(page(origin, path, keys["east"]), (200,)) == {"items": []}, "Fresh database was not empty")
    with closing(sqlite3.connect(copied.as_uri() + "?mode=ro", uri=True)) as db:
        verify(db.execute("PRAGMA foreign_key_check").fetchall() == [], "Restored database has invalid references")
    return {"status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
            "core_sha256": hashlib.sha256(Path(args.core).read_bytes()).hexdigest(), "framework": framework,
            "source_definition_digest": manifest["definition_digest"], "books": len(order), "page_sizes": [2, 2, 1],
            "restart_read_current_parent": True, "backup_read_snapshot_parent": True,
            "other_role": "invalid_cursor", "same_token_reassigned_role": "invalid_cursor",
            "revoked_grant": "forbidden", "replacement_grant": "invalid_cursor",
            "independent_database_with_same_manifest_and_grants": "invalid_cursor", "foreign_key_violations": 0}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "php", "composer"):
        cli.add_argument("--" + name, required=True, type=executable)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    verify(os.getenv("COMPOSER_DISABLE_NETWORK") == "1" and os.getenv("COMPOSER_CACHE_DIR"),
           "Disable Composer networking and supply a populated cache")
    signal.signal(signal.SIGTERM, interrupt)
    with TemporaryDirectory(prefix="nx-join-restore-") as temp:
        report = json.dumps(run(args, Path(temp)), indent=2) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
