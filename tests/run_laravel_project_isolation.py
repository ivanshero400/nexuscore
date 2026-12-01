#!/usr/bin/env python3
"""Exercise service-grant rotation and project isolation on two detached Laravel applications."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from local_client import Api, Project
from php_catalog_fixture import install_laravel
from releases import verify
from restart import stop
from run_database_recovery import executable, interrupt, loopback_port, private_database_core
from run_inventory_grant_wait import database_worker
from run_laravel_inventory import replace_grants
from run_php_fpm_catalog import wait_for
from run_standalone_flask import clean_env

ROOT = Path(__file__).resolve().parents[1]


def request(base, role_token, method, path, body=None, headers=None):
    with closing(Api(base, role_token)) as api:
        status, raw = api.raw(method, path, body, headers)
    return status, json.loads(raw) if raw else None


def status_is(reply, codes):
    status, body = reply
    if status not in codes:
        error = body.get("error", {}) if isinstance(body, dict) else {}
        raise AssertionError(f"Expected {codes}, received HTTP {status} ({error.get('code','unknown')})")
    return body


@contextmanager
def gateway(php, app, db, grants):
    address = f"127.0.0.1:{loopback_port()}"
    base = "http://" + address
    proc = subprocess.Popen([php, "-S", address, "-t", "public", "public/index.php"], cwd=app,
                            env={**clean_env(), "NEXUS_PROJECT_DB": str(db), "NEXUS_PROJECT_GRANTS_FILE": str(grants)},
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        def listening():
            verify(proc.poll() is None, "PHP server exited during startup")
            try:
                return request(base, "", "GET", "/healthz")[0] in (200, 503)
            except OSError:
                return False
        wait_for(listening, "Private Laravel gateway did not respond")
        yield base, proc.pid
    finally:
        stop(proc)


def export_project(args, spec, app):
    with private_database_core(args.core) as native:
        project = Project(native.base, native.admin, "neighbor-isolation")
        try:
            project.provision(spec)
            project.editor.call("POST", project.path + "/freeze", {})
            cmd = [sys.executable, "-B", ROOT / "sdk/standalone/export_project.py", "--url", native.base,
                   "--project-id", project.path.rsplit("/", 1)[1], "--out", app]
            subprocess.run(cmd, cwd=app.parent, stdin=subprocess.DEVNULL, capture_output=True, check=True,
                           env={**clean_env(), "NEXUS_PROJECT_KEY": project.editor.token}, timeout=30)
        finally:
            project.editor.close()
            project.deploy.close()


def parked_write(base, pid, db, grants, path, admitted, replacement):
    with closing(sqlite3.connect(db)) as lock, ThreadPoolExecutor(1) as client:
        lock.execute("BEGIN IMMEDIATE")
        pending = client.submit(request, base, admitted, "PATCH", path, {"price": 999})
        try:
            wait_for(lambda: database_worker([pid], db), "Admitted PHP writer did not open the test database", 3)
            verify(not pending.done(), "Writer completed while the operator held the write lock")
            replace_grants(grants, replacement)
        finally:
            lock.rollback()
        result = pending.result(timeout=8)
        status_is(result, (403,))
        return result[0]


def make_db(php, app, path):
    subprocess.run([php, "bin/init-project.php"], cwd=app, env={**clean_env(), "NEXUS_PROJECT_DB": str(path)},
                   capture_output=True, check=True, timeout=15)


def contents(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT id,title,price,seller FROM r_books ORDER BY id").fetchall()


def run(args):
    verify(sys.platform.startswith("linux") and os.getenv("COMPOSER_DISABLE_NETWORK") == "1"
           and os.getenv("COMPOSER_CACHE_DIR"), "Use the Linux offline Composer fixture")
    started = datetime.now(timezone.utc).isoformat()
    with TemporaryDirectory(prefix="nx-project-isolation-") as tmp:
        work = Path(tmp)
        app, other = work / "app", work / "other"
        if args.example is None:
            spec = json.loads((ROOT / "sdk/standalone/examples/publisher-project.json").read_bytes())
            export_project(args, spec, app)
        else:
            shutil.copytree(args.example, app)
        manifest = json.loads((app / "manifest.json").read_bytes())
        export_project(args, manifest["spec"], other)
        neighbor = json.loads((other / "manifest.json").read_bytes())
        verify(manifest["project_id"] != neighbor["project_id"] and manifest["definition_digest"] == neighbor["definition_digest"],
               "Expected two authentic projects with the same definition and different identities")
        shipped_runtime = {}
        for name in ("project.php", "bootstrap/app.php", "routes/project.php", "public/index.php",
                     "app/Http/Controllers/ProjectController.php", "bin/init-project.php", "composer.lock"):
            first_bytes = (app / name).read_bytes()
            verify(first_bytes == (other / name).read_bytes(), "The two projects were built with different runtimes")
            shipped_runtime[name] = hashlib.sha256(first_bytes).hexdigest()
        for directory in (app, other):
            install_laravel(args.php, args.composer, directory, work / "composer", project=True)
        data, data_other = work / "store.sqlite", work / "neighbor.sqlite"
        grants, other_grants = work / "keys.json", work / "neighbor-keys.json"
        make_db(args.php, app, data)
        make_db(args.php, other, data_other)
        before = {role: secrets.token_urlsafe(32) for role in ("east", "west")}
        other_keys = {role: secrets.token_urlsafe(32) for role in ("east", "west")}
        replace_grants(grants, before)
        replace_grants(other_grants, other_keys)
        route = "/v1/projects/" + manifest["project_id"] + "/data/books"
        foreign = "/v1/projects/" + neighbor["project_id"] + "/data/books"
        with gateway(args.php, app, data, grants) as (base, pid), gateway(args.php, other, data_other, other_grants) as (peer, _):
            book = {"title": "Field guide", "price": 12}
            first = status_is(request(base, before["east"], "POST", route, book), (200, 201))
            record = route + "/" + first["id"]
            acknowledged = status_is(request(base, before["east"], "PATCH", record, {"price": 15}), (200, 204))
            if acknowledged and "price" in acknowledged:
                verify(acknowledged["price"] == 15, "The acknowledged price differs from the request")
            status_is(request(peer, other_keys["west"], "POST", foreign, {"title": "Independent title", "price": 25}), (200, 201))
            neighbor_sale = contents(data_other)
            status_is(request(base, before["west"], "PATCH", record, {"price": 21}), (404,))
            status_is(request(base, before["west"], "DELETE", record), (404,))
            status_is(request(base, "", "GET", record), (401,))
            status_is(request(base, other_keys["east"], "GET", record), (403,))
            status_is(request(peer, before["east"], "GET", foreign), (403,))
            status_is(request(base, before["east"], "GET", foreign), (403, 404))
            disallowed_method = request(base, before["west"], "POST", route.removesuffix("books") + "publishers",
                                        {"name": "Test press"})
            status_is(disallowed_method, (403,))
            unsupported_verb = request(base, before["east"], "PUT", record, {"price": 16})
            status_is(unsupported_verb, (405,))
            status_is(request(base, before["east"], "GET", route + "?unsupported=1"), (400,))
            status_is(request(base, before["east"], "POST", route, book, {"Idempotency-Key": "buy-once"}), (400,))
            fresh = {**before, "east": secrets.token_urlsafe(32)}
            retired = parked_write(base, pid, data, grants, record, before["east"], fresh)
            # Recover the same bearer under another alias. A request already admitted as east must still fail.
            rebound = {"west": fresh["east"], "east": secrets.token_urlsafe(32)}
            reassigned = parked_write(base, pid, data, grants, record, fresh["east"], rebound)
            status_is(request(base, before["east"], "GET", record), (403,))
            status_is(request(base, fresh["east"], "GET", record), (404,))
            verify(status_is(request(base, rebound["east"], "GET", record), (200,))["price"] == 15,
                   "An unauthorized or retired caller changed the price")
            replace_grants(grants, {"east": rebound["east"], "west": rebound["east"]})
            ambiguous = request(base, rebound["east"], "PATCH", record, {"price": 22})
            status_is(ambiguous, (503,))
            replace_grants(grants, rebound)
            verify(contents(data_other) == neighbor_sale, "Neighbor order changed")
        with gateway(args.php, app, data_other, grants) as (wrong, _):
            wrong_health = request(wrong, "", "GET", "/healthz")
            status_is(wrong_health, (503,))
            status_is(request(wrong, rebound["east"], "POST", route, book), (503,))
        with gateway(args.php, app, data, grants) as (restarted, _):
            actual = status_is(request(restarted, rebound["east"], "GET", record), (200,))
            verify(actual["id"] == first["id"] and actual["price"] == 15 and "note" not in actual and "seller" not in actual,
                   "Restart changed the purchase or its projection")
        verify(contents(data) == [(first["id"], "Field guide", 15, "east")] and contents(data_other) == neighbor_sale
               and len(neighbor_sale) == 1, "Unexpected persisted order(s)")
    return {"status": "passed", "started_utc": started, "completed_utc": datetime.now(timezone.utc).isoformat(),
            "core_sha256": hashlib.sha256(Path(args.core).read_bytes()).hexdigest(), "different_project_ids": True,
            "same_definition_digest": True, "queued_rotation_http": retired, "queued_role_reassignment_http": reassigned,
            "runtime_sha256": shipped_runtime, "role_denied_method_http": disallowed_method[0],
            "unsupported_method_http": unsupported_verb[0], "ambiguous_grants_http": ambiguous[0],
            "wrong_project_database_health_http": wrong_health[0], "remaining_orders_per_project": [1, 1],
            "acknowledged_price_after_restart": 15, "neighbor_price_after_restart_check": neighbor_sale[0][2]}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for tool in ("core", "composer", "php"):
        cli.add_argument("--" + tool, type=executable, required=True)
    cli.add_argument("--example", type=Path, help="Pristine publisher project export; defaults to generating one")
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    encoded = json.dumps(run(args), indent=2) + "\n"
    if args.output:
        args.output.write_text(encoded)
    print(encoded, end="")
