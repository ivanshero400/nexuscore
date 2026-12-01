#!/usr/bin/env python3
"""Exercise independent key rotation and catalog integrity recovery in private PHP and Laravel copies."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import tempfile

from local_client import Api
from php_catalog_fixture import install_laravel, new_keys, php_catalog_app, prepare_bookstore
from releases import verify
from run_standalone_catalog import private_json


def replace_keys(path, keys):
    staged = path.with_suffix(".new")
    private_json(staged, keys)
    os.replace(staged, path)


def denied(api, path, status, code):
    body = api.call("GET", path, expect=(status,))
    verify(set(body) == {"error"} and body["error"]["code"] == code, "Unexpected catalog refusal")
    return {"http": status, "code": code}


def probe(target, sample, work, php, composer):
    directory = work / target
    manifest = prepare_bookstore(sample, directory, target)
    if target == "laravel":
        install_laravel(php, composer, directory, work / "composer-home")

    route = f"/v1/projects/{manifest['project_id']}/data/books"
    key_path = work / (target + "-keys.json")
    keys = new_keys(manifest["scopes"])
    private_json(key_path, keys)
    db = directory / "catalog.sqlite"
    verify(hashlib.sha256(db.read_bytes()).hexdigest() == manifest["catalog_sha256"], "Unexpected starting database")
    original = work / (target + "-original.sqlite")
    shutil.copyfile(db, original)
    with php_catalog_app(php, directory, key_path) as base, closing(Api(base, keys["seller_a"])) as seller, \
            closing(Api(base, keys["catalog"])) as catalog:
        first = seller.call("GET", route)
        listed = catalog.call("GET", route)
        verify(len(first) == 3 and len(listed) == 4 and any(not row["published"] for row in first),
               "Expected distinct seller and public scopes")
        rotated = {**keys, "seller_a": secrets.token_urlsafe(32)}
        replace_keys(key_path, rotated)
        old = denied(seller, route, 403, "forbidden")
        with closing(Api(base, rotated["seller_a"])) as current:
            verify(current.call("GET", route) == first and catalog.call("GET", route) == listed,
                   "Rotating a seller key changed the snapshot or the neighboring grant")
            replace_keys(key_path, {**rotated, "seller_b": rotated["seller_a"]})
            invalid = denied(current, route, 503, "catalog_unavailable")
            replace_keys(key_path, rotated)
            verify(current.call("GET", route) == first, "A repaired grant file did not recover reads")
            changed = work / (target + "-different.sqlite")
            shutil.copyfile(original, changed)
            with closing(sqlite3.connect(changed)) as other:
                other.execute("PRAGMA user_version=7")
                verify(other.execute("PRAGMA integrity_check").fetchone() == ("ok",), "Invalid alternate fixture")
            verify(hashlib.sha256(changed.read_bytes()).hexdigest() != manifest["catalog_sha256"],
                   "Integrity-control database unexpectedly matches")
            os.replace(changed, db)
            verify(current.call("GET", "/healthz") == {"status": "ok"}, "Lightweight liveness check failed")
            wrong = denied(current, route, 503, "catalog_unavailable")
            os.replace(original, db)
            verify(current.call("GET", route) == first and catalog.call("GET", route) == listed,
                   "Restoring the original snapshot failed to recover exact rows")
            db.rename(original)
            missing = denied(current, "/healthz", 503, "catalog_unavailable")
            denied(current, route, 503, "catalog_unavailable")
            original.rename(db)
            verify(current.call("GET", "/healthz") == {"status": "ok"} and current.call("GET", route) == first,
                   "Returning the fixture file did not restore normal reads")
    return {"rotated_key_without_restart": old, "unchanged_neighbor_rows": len(listed),
            "duplicate_key_configuration": invalid, "changed_but_valid_sqlite": wrong,
            "health_on_digest_mismatch_http": 200, "health_on_missing_sqlite": missing,
            "restored_seller_rows": len(first), "same_listener_recovered": True}


def run(php, plain, composer, laravel):
    with tempfile.TemporaryDirectory(prefix="nexus-php-recovery-") as tmp:
        work = Path(tmp)
        outcomes = {"php": probe("php", plain, work, php, composer)}
        if laravel:
            outcomes["laravel"] = probe("laravel", laravel, work, php, composer)
    return {"status": "passed", "targets": outcomes, "completed_utc": datetime.now(timezone.utc).isoformat()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--php", required=True, type=os.path.abspath)
    parser.add_argument("--catalog", required=True, type=Path, help="generated synthetic PHP bookstore")
    parser.add_argument("--laravel", type=Path, help="generated synthetic Laravel bookstore")
    parser.add_argument("--composer", type=os.path.abspath)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if bool(args.laravel) != bool(args.composer):
        parser.error("--laravel and --composer must be supplied together")
    result = run(args.php, args.catalog, args.composer, args.laravel)
    report = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
