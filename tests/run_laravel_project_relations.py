#!/usr/bin/env python3
"""Verify a two-seller reference graph over native HTTP and detached Laravel with SQLite."""
import argparse
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from uuid import UUID

from local_client import Api, Project, local_address
from php_catalog_fixture import install_laravel, php_version
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_laravel_project_export import EXAMPLES, export, gateway
from run_queue_recovery import local_docker
from run_standalone_catalog import private_json
from run_standalone_flask import clean_env, inspect_bundle
from run_standalone_php_catalog import publish_example


SPEC_FILE = EXAMPLES / "publisher-relations.json"
ROLES = ("catalog", "east", "west")
INVALID = (400, "invalid_input")
FORBIDDEN = (403, "forbidden")
MISSING = (404, "not_found")
CONFLICT = (409, "constraint_conflict")
UNKNOWN = "00000000-0000-0000-0000-000000000000"


class CatalogCases:
    def __init__(self, path, grants):
        self.path = path + "/data/"
        self.grants = grants
        self.ids = {}
        self.outcomes = {}

    def call(self, base, label, role, method, endpoint, expected, body=None, *, create=None):
        for alias, value in self.ids.items():
            endpoint = endpoint.replace("@" + alias, value)
        if body is not None:
            body = {k: self.ids.get(v[1:], v) if isinstance(v, str) and v.startswith("@") else v
                    for k, v in body.items()}
        with closing(Api(base, self.grants[role])) as client:
            status, raw = client.raw(method, self.path + endpoint, body)
        payload = json.loads(raw)
        if isinstance(expected, tuple):
            observed = (status, payload.get("error", {}).get("code") if isinstance(payload, dict) else None)
            verify(observed == expected, f"{label}: expected {expected}, received {observed}")
            self.outcomes[label] = list(observed)
            return
        verify(status == 200, f"{label}: expected 200, received {status}")
        if create:
            uid = payload["id"]
            verify(str(UUID(uid)) == uid and uid not in self.ids.values(), f"{label}: invalid created UUID")
            self.ids[create] = uid
        encoded = json.dumps(payload)
        for alias, value in self.ids.items():
            encoded = encoded.replace(value, "@" + alias)
        normalized = json.loads(encoded)
        verify(normalized == expected, f"{label}: unexpected fields, values or linked IDs")
        self.outcomes[label] = [status, normalized]

    def first(self, base):
        def call(*args, **kwargs):
            self.call(base, *args, **kwargs)

        for role in ROLES:
            call("empty_publishers_" + role, role, "GET", "publishers", [])
        for alias, name in (("press", "Morning Press"), ("group", "Riverside"), ("agent", "Book Distribution")):
            call("create_" + alias, "catalog", "POST", "publishers", {"id": "@" + alias, "name": name},
                 {"name": name}, create=alias)
        press = {"id": "@press", "name": "Morning Press"}
        call("shared_parent_visible", "west", "GET", "publishers/@press", press)
        call("update_parent", "catalog", "PATCH", "publishers/@press", {**press, "name": "Morning Books"},
             {"name": "Morning Books"})
        call("seller_parent_write_denied", "east", "PATCH", "publishers/@press", FORBIDDEN, {"name": "Other"})
        call("seller_parent_delete_denied", "west", "DELETE", "publishers/@group", FORBIDDEN)
        call("catalog_cannot_read_books", "catalog", "GET", "books", FORBIDDEN)

        amber = {"id": "@amber", "title": "Amber", "publisher_id": "@press", "distributor_id": "@agent"}
        blue = {"id": "@blue", "title": "Blue", "publisher_id": "@group", "distributor_id": None}
        call("create_east_both_refs", "east", "POST", "books", amber, {
            "title": "Amber", "publisher_id": self.ids["press"].upper(),
            "distributor_id": self.ids["agent"].upper()}, create="amber")
        call("create_west_optional_omitted", "west", "POST", "books", blue,
             {"title": "Blue", "publisher_id": "@group"}, create="blue")
        call("uppercase_child_id", "east", "GET", "books/" + self.ids["amber"].upper(), amber)
        call("uppercase_parent_id", "west", "GET", "publishers/" + self.ids["press"].upper(),
             {**press, "name": "Morning Books"})
        call("east_scoped_books", "east", "GET", "books", [amber])
        call("west_scoped_books", "west", "GET", "books", [blue])
        call("west_read_other_child", "west", "GET", "books/@amber", MISSING)
        call("west_reassign_other_child", "west", "PATCH", "books/@amber", MISSING, {"publisher_id": "@group"})
        call("east_delete_other_child", "east", "DELETE", "books/@blue", MISSING)
        call("ref_projection", "east", "GET", "books/@amber?fields=publisher_id,distributor_id",
             {"publisher_id": "@press", "distributor_id": "@agent"})
        call("partition_not_writable", "east", "PATCH", "books/@amber", INVALID, {"seller": "west"})
        call("required_parent_missing", "west", "POST", "books", INVALID, {"title": "Broken"})
        call("required_parent_null", "east", "PATCH", "books/@amber", INVALID, {"publisher_id": None})
        for label, bad in (("compact", self.ids["press"].replace("-", "")),
                           ("braced", "{" + self.ids["press"] + "}"), ("numeric", 42)):
            call("invalid_ref_" + label, "east", "PATCH", "books/@amber", INVALID, {"publisher_id": bad})
        call("unknown_required_ref_insert", "west", "POST", "books", CONFLICT, {"title": "Missing", "publisher_id": UNKNOWN})
        call("unknown_optional_ref_insert", "west", "POST", "books", CONFLICT,
             {"title": "Missing", "publisher_id": "@press", "distributor_id": UNKNOWN})
        call("unknown_ref_rollback", "east", "PATCH", "books/@amber", CONFLICT,
             {"title": "Should roll back", "distributor_id": UNKNOWN})
        call("failed_writes_preserved_book", "east", "GET", "books/@amber", amber)
        call("failed_inserts_absent", "west", "GET", "books", [blue])
        call("required_ref_prevents_delete", "catalog", "DELETE", "publishers/@press", CONFLICT)
        call("optional_ref_prevents_delete", "catalog", "DELETE", "publishers/@agent", CONFLICT)
        call("clear_optional_ref", "east", "PATCH", "books/@amber", {**amber, "distributor_id": None}, {"distributor_id": None})
        call("released_optional_parent", "catalog", "DELETE", "publishers/@agent", {"id": "@agent"})
        call("switch_required_parent", "east", "PATCH", "books/@amber",
             {**amber, "publisher_id": "@group", "distributor_id": None}, {"publisher_id": "@group"})
        call("released_required_parent", "catalog", "DELETE", "publishers/@press", {"id": "@press"})

    def second(self, base):
        def call(*args, **kwargs):
            self.call(base, *args, **kwargs)

        amber = {"id": "@amber", "title": "Amber", "publisher_id": "@group", "distributor_id": None}
        blue = {"id": "@blue", "title": "Blue", "publisher_id": "@group", "distributor_id": None}
        call("persisted_east", "east", "GET", "books", [amber])
        call("persisted_west", "west", "GET", "books", [blue])
        call("deleted_parent_stays_absent", "east", "GET", "publishers/@agent", MISSING)
        call("parent_still_in_use", "catalog", "DELETE", "publishers/@group", CONFLICT)
        call("create_new_parent", "catalog", "POST", "publishers", {"id": "@new", "name": "North Press"},
             {"name": "North Press"}, create="new")
        call("move_after_restart", "east", "PATCH", "books/@amber",
             {**amber, "publisher_id": "@new"}, {"publisher_id": "@new"})
        call("west_still_holds_parent", "catalog", "DELETE", "publishers/@group", CONFLICT)
        call("west_deletes_own_child", "west", "DELETE", "books/@blue", {"id": "@blue"})
        call("parent_released_by_delete", "catalog", "DELETE", "publishers/@group", {"id": "@group"})
        call("cannot_link_deleted_parent", "west", "POST", "books", CONFLICT,
             {"title": "Retired", "publisher_id": "@group"})
        ochre = {"id": "@ochre", "title": "Ochre", "publisher_id": "@new", "distributor_id": "@new"}
        call("new_child_after_restart", "west", "POST", "books", ochre,
             {"title": "Ochre", "publisher_id": "@new", "distributor_id": "@new"}, create="ochre")
        call("east_cannot_read_new_west_book", "east", "GET", "books/@ochre", MISSING)
        call("west_final_state", "west", "GET", "books", [ochre])


def native(core, app):
    with private_database_core(core) as src, ExitStack() as stack:
        project = Project(src.base, src.admin, "publisher-relations")
        stack.callback(project.editor.close)
        stack.callback(project.deploy.close)
        project.provision(json.loads(SPEC_FILE.read_bytes()))
        frozen = project.editor.call("POST", project.path + "/freeze", {})
        grants = {role: stack.enter_context(closing(project.issue("role:" + role))).token for role in ROLES}
        cases = CatalogCases(project.path, grants)
        cases.first(src.base)
        cases.second(src.base)
        project_id = project.path.rsplit("/", 1)[1]
        plan = export(src.base, project_id, project.editor.token, plan=True)
        verify(plan["counts"]["references"] == 2, "Preflight missed a declared reference")
        export(src.base, project_id, project.editor.token, app)
        inspect_bundle(app, [src.admin, project.editor.token, project.deploy.token, *grants.values(), *cases.ids.values()],
                       entrypoint="public/index.php")
    verify(src.process.poll() is not None, "Source API still running")
    with socket.socket() as sock:
        sock.settimeout(1)
        verify(sock.connect_ex(local_address(src.base)) != 0, "Source API still accepts connections")
    verify(not subprocess.check_output([*local_docker(), "ps", "--all", "--quiet", "--filter", "id=" + src.container],
                                       timeout=10).strip(), "Source PostgreSQL container still exists")
    return project.path, frozen["digest"], plan, cases.outcomes


def check_database(db_path, ids):
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        refs = {(r[3], r[2], r[4]) for r in db.execute("PRAGMA foreign_key_list(r_books)")}
        verify(refs == {(name, "r_publishers", "id") for name in ("publisher_id", "distributor_id")},
               "Migration did not create both foreign keys")
        verify(db.execute("PRAGMA foreign_key_check").fetchall() == [], "Orphaned references")
        verify(db.execute("SELECT id,name FROM r_publishers").fetchall() == [(ids["new"], "North Press")],
               "Unexpected final publisher state")
        actual = db.execute("SELECT id,title,seller,publisher_id,distributor_id FROM r_books ORDER BY seller").fetchall()
        verify(actual == [(ids["amber"], "Amber", "east", ids["new"], None),
                          (ids["ochre"], "Ochre", "west", ids["new"], ids["new"])],
               "Stored rows or relationship links differ from successful HTTP writes")


def run(args, work):
    verify(os.environ.get("COMPOSER_DISABLE_NETWORK") == "1" and os.environ.get("COMPOSER_CACHE_DIR"),
           "Use a populated offline Composer cache")
    pristine, app = work / "pristine", work / "app"
    path, digest, plan, source = native(args.core, pristine)
    shutil.copytree(pristine, app)
    framework = install_laravel(args.php, args.composer, app, work / "composer", project=True)
    grants = {role: secrets.token_urlsafe(32) for role in ROLES}
    keys, db = work / "grants.json", work / "store.sqlite"
    private_json(keys, grants)
    env = {**clean_env(), "NEXUS_PROJECT_GRANTS_FILE": str(keys), "NEXUS_PROJECT_DB": str(db)}
    subprocess.run([args.php, "bin/init-project.php"], env=env, cwd=app, check=True, capture_output=True, timeout=15)
    target = CatalogCases(path, grants)
    with gateway(args.php, app, env) as base:
        target.first(base)
    before_restart = len(target.outcomes)
    with gateway(args.php, app, env) as base:
        target.second(base)
    verify(source == target.outcomes, "Native and detached HTTP outcomes differ")
    check_database(db, target.ids)
    if args.example_out:
        publish_example(pristine, args.example_out)
    return {"status": "passed", "core_sha256": hashlib.sha256(Path(args.core).read_bytes()).hexdigest(),
            "spec_file_sha256": hashlib.sha256(SPEC_FILE.read_bytes()).hexdigest(), "definition_digest": digest,
            "source_process_and_database_removed": True, "source_data_and_credentials_excluded": True,
            "framework": framework, "php": php_version(args.php), "references": plan["inventory"]["references"],
            "http_cases_compared": len(source), "after_laravel_restart": len(source) - before_restart,
            "sqlite_foreign_keys_verified": 2, "sqlite_foreign_key_check": "clean", "normalized_http_outcomes": target.outcomes}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "php", "composer"):
        cli.add_argument("--" + name, type=executable, required=True)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--example-out", type=Path)
    args = cli.parse_args()
    if args.example_out:
        verify(not os.path.lexists(args.example_out), "Choose a fresh output directory for the example")
    signal.signal(signal.SIGTERM, interrupt)
    started = datetime.now(timezone.utc).isoformat()
    with TemporaryDirectory(prefix="nx-project-relations-") as directory:
        report = run(args, Path(directory))
    report.update(started_utc=started, completed_utc=datetime.now(timezone.utc).isoformat())
    encoded = json.dumps(report, indent=2) + "\n"
    if args.output:
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")
