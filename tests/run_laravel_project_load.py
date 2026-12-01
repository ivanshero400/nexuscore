#!/usr/bin/env python3
"""Verify concurrent two-seller reads and writes on a detached Laravel publisher project."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
from threading import Lock
from uuid import UUID

from load import host_limits
from local_client import Api
from php_catalog_fixture import install_laravel, php_version
from releases import verify
from restart import stop
from run_database_recovery import executable, interrupt
from run_php_fpm_catalog import fpm_catalog_app
from run_php_fpm_load import artisan_caches, fpm_options, group_usage
from run_standalone_catalog import private_json
from run_standalone_catalog_load import CLIENTS, QUEUE_CAPACITY, measure_arrivals, metadata_ok
from run_standalone_flask import clean_env, inspect_bundle
from run_worker_recovery import direct_children

SDK = Path(__file__).resolve().parents[1] / "sdk/standalone"
sys.path.insert(0, str(SDK))
from export_project import compile_application, write_application

SELLERS = ("east", "west")
RATES = (100, 500, 1000)


def row_id(value):
    try:
        identifier = UUID(value)
    except (AttributeError, TypeError, ValueError):
        return False
    return identifier.version == 4 and str(identifier) == value


class Sales:
    def __init__(self, base, manifest, grants):
        self.base = base
        self.path = f"/v1/projects/{manifest['project_id']}/data/books"
        self.version = str(manifest["definition_version"])
        self.headers = {seller: {"Authorization": "Bearer " + token} for seller, token in grants.items()}
        self.expected = {}
        self.control = {}
        self.lock = Lock()
        with closing(Api(base)) as api:
            for seller in SELLERS:
                book = {"title": seller + "-control", "price": 1, "published": True}
                created = api.call("POST", self.path, book, headers=self.headers[seller], expect=(200,))
                verify(self.register(created, book, seller), "Control write failed")
                self.control[seller] = created

    def register(self, result, book, seller):
        if not isinstance(result, dict) or not row_id(result.get("id")):
            return False
        uid = result["id"]
        if result != {"id": uid, **book} or type(result["price"]) is not int or type(result["published"]) is not bool:
            return False
        with self.lock:
            if uid in self.expected:
                return False
            self.expected[uid] = (seller, book["title"], book["price"], int(book["published"]), None)
        return True

    def stage(self, pids, rate, seconds):
        observed = set()
        writes_before = len(self.expected)

        def warm(api):
            verify(api.call("GET", "/healthz") == {"status":"ok"}, "Client warm-up failed")

        def send(api, seller, sequence):
            op = (sequence // len(SELLERS)) % 4
            book = None
            method, endpoint = "GET", self.path
            if op < 2:
                method = "POST"
                book = {"title": f"{seller}-{rate}-{sequence}", "price": 100 + sequence, "published": op == 0}
            elif op == 2:
                endpoint += "/" + self.control[seller]["id"]
            else:
                endpoint += "?fields=id,title&limit=5"
            status, raw, headers = api.raw_with_headers(method, endpoint, book, self.headers[seller])
            if status != 200:
                return f"http_{status}"
            if not metadata_ok(headers, self.version):
                return "response_metadata_mismatch"
            try:
                result = json.loads(raw)
            except ValueError:
                return "invalid_json"
            if op < 2:
                valid = self.register(result, book, seller)
            elif op == 2:
                valid = result == self.control[seller] and result.get("published") is True and type(result.get("price")) is int
            else:
                valid = isinstance(result, list) and 1 <= len(result) <= 5
                page = set()
                for item in result if valid else ():
                    if (not isinstance(item, dict) or set(item) != {"id", "title"} or not row_id(item["id"])
                            or not isinstance(item["title"], str) or not item["title"].startswith(seller + "-")):
                        valid = False
                        break
                    page.add((seller, item["id"], item["title"]))
                if valid:
                    valid = len(page) == len(result)
                    with self.lock:
                        observed.update(page)
            return "valid" if valid else "content_or_scope_mismatch"

        result = measure_arrivals(self.base, pids, rate, seconds, SELLERS, warm, send, sample_usage=group_usage)
        verify(all(self.expected.get(uid, ())[:2] == (seller, title) for seller, uid, title in observed),
               "A list contained a row not acknowledged for its seller")
        writes = len(self.expected) - writes_before
        result.update(acknowledged_posts=writes, verified_gets=result["valid_responses"] - writes)
        return result

    def reconcile(self, db):
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            verify(conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite integrity check failed")
            verify(conn.execute("SELECT count(*) FROM r_publishers").fetchone() == (0,), "Unrelated resource changed")
            actual = {uid: tuple(row) for uid, *row in conn.execute("SELECT id,seller,title,price,published,note FROM r_books")}
        verify(actual == self.expected, "Persisted rows differ from the entire set of acknowledged writes")
        return dict(sorted(Counter(row[0] for row in actual.values()).items()))

    def restart_check(self, project_id):
        other_project = ("1" if project_id[0] == "0" else "0") + project_id[1:]
        foreign_path = self.path.replace(project_id, other_project)
        with closing(Api(self.base)) as api:
            for i, seller in enumerate(SELLERS):
                auth = self.headers[seller]
                own = self.control[seller]
                verify(api.call("GET", self.path + "/" + own["id"], headers=auth) == own, "Lost control row")
                other = self.control[SELLERS[1-i]]
                for endpoint, status, code in ((self.path + "/" + other["id"], 404, "not_found"),
                                               (foreign_path, 403, "forbidden")):
                    response, raw = api.raw("GET", endpoint, headers=auth)
                    verify(response == status and json.loads(raw)["error"]["code"] == code,
                           "Unexpected cross-scope or cross-project response")


def run(args, work):
    verify(os.geteuid() != 0, "Run the private FPM fixture as an unprivileged user")
    verify(os.getenv("COMPOSER_DISABLE_NETWORK") == "1" and os.getenv("COMPOSER_CACHE_DIR"),
           "Set COMPOSER_DISABLE_NETWORK=1 and provide an existing private Composer cache")
    manifest = json.loads((args.example / "manifest.json").read_bytes())
    verify(manifest["format"] == "nexuscore.laravel-project.v1" and
           manifest["spec"] == json.loads((SDK / "examples/publisher-project.json").read_bytes()),
           "Use the detached synthetic publisher project from the acceptance drill")
    files = inspect_bundle(args.example, [], entrypoint="public/index.php")
    reference = work / "reference"
    reference.mkdir()
    schema = {"mode": "production", "version": manifest["definition_version"],
              "digest": manifest["definition_digest"], "spec": manifest["spec"]}
    sql, manifest_bytes = compile_application(schema, manifest["project_id"])
    write_application(reference, sql, manifest_bytes)
    verify(inspect_bundle(reference, [], entrypoint="public/index.php") == files, "Example differs from this checkout")
    app = work / "app"
    shutil.copytree(args.example, app)
    framework = install_laravel(args.php, args.composer, app, work / "composer-home", project=True)["framework"]
    grants = {seller: secrets.token_urlsafe(32) for seller in SELLERS}
    keys, db = work / "grants.json", work / "live.sqlite"
    private_json(keys, grants)
    env = {**clean_env(), "NEXUS_PROJECT_DB": str(db), "NEXUS_PROJECT_GRANTS_FILE": str(keys)}
    subprocess.run([args.php, "bin/init-project.php"], env=env, cwd=app, check=True, capture_output=True, timeout=15)
    stages = []
    with artisan_caches(args.php, app) as caches, fpm_catalog_app(
            args.fpm, args.nginx, app, keys, work / "fpm", project_db=db) as gateway:
        workers = gateway.workers()
        nginx = direct_children(gateway.nginx)
        verify(len(nginx) == 1 and len(workers) == 2, "Unexpected size of private gateway pool")
        pids = (gateway.master.pid, gateway.nginx.pid, *workers, *nginx)
        sales = Sales(gateway.base, manifest, grants)
        for rate in RATES:
            stage = sales.stage(pids, rate, args.seconds)
            stage["verified_sqlite_rows_by_seller"] = sales.reconcile(db)
            verify(gateway.workers() == workers and direct_children(gateway.nginx) == nginx, "Pool membership changed")
            stages.append(stage)
        stop(gateway.master)
        gateway.start_master()
        sales.restart_check(manifest["project_id"])
        counts = sales.reconcile(db)
    return {"definition_digest": manifest["definition_digest"], "definition_version": manifest["definition_version"],
            "manifest_sha256": files["manifest.json"], "framework": framework,
            "php_cli": php_version(args.php), "fpm": fpm_options(args.fpm, True), "artisan": caches,
            "host": host_limits(), "fpm_workers": 2, "nginx_workers": 1,
            "client_workers": CLIENTS, "client_queue_capacity": QUEUE_CAPACITY,
            "seconds_per_stage": args.seconds, "workload": "Two seller roles alternate POST, POST, point GET, projected list GET",
            "server_usage": "Summed CPU and RSS of both masters and all three workers. Shared pages count per process.",
            "setup_control_posts": 2, "stages": stages, "sqlite_rows_after_fpm_restart": counts,
            "restart_verified_scope_and_foreign_project_refusals": True,
            "all_transmitted_responses_correct": all(stage["errors"] == 0 for stage in stages)}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for option in ("php", "composer", "nginx", "fpm"):
        cli.add_argument("--" + option, required=True, type=executable)
    cli.add_argument("--example", type=Path, required=True)
    cli.add_argument("--seconds", type=int, choices=range(1, 11), default=3)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    started = datetime.now(timezone.utc).isoformat()
    with tempfile.TemporaryDirectory(prefix="nx-project-load-") as temp:
        report = run(args, Path(temp))
    report.update(started_utc=started, completed_utc=datetime.now(timezone.utc).isoformat())
    encoded = json.dumps(report, indent=2) + "\n"
    if args.output:
        args.output.write_text(encoded)
    print(encoded, end="")
    sys.exit(0 if report["all_transmitted_responses_correct"] else 1)
