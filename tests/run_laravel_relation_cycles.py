#!/usr/bin/env python3
"""Compare cyclic and self-referencing records through the native and detached Laravel APIs."""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
from tempfile import TemporaryDirectory

from local_client import Api, Project
from php_catalog_fixture import install_laravel
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_laravel_project_export import export, gateway
from run_standalone_catalog import private_json
from run_standalone_flask import clean_env


def definition():
    edges = {"folders": {"parent_id": "folders", "shelf_id": "shelves"},
             "shelves": {"folder_id": "folders"}}
    resources = []
    grants = {}
    for table, fields in edges.items():
        columns = [{"name": "title", "type": "text", "required": True}]
        columns += [{"name": field, "type": "uuid", "references": target} for field, target in fields.items()]
        resources.append({"name": table, "fields": columns})
        grants[table] = {"methods": ["GET", "POST", "PATCH", "DELETE"], "fields": [f["name"] for f in columns]}
    return {"resources": resources, "policies": {
        "librarian": grants, "indexer": {"folders": {"methods": ["GET", "PATCH"], "fields": ["shelf_id"]}}}}


def exercise(api, indexer, project_path):
    data = project_path + "/data/"
    folder = api.call("POST", data + "folders", {"title": "Archive"})
    shelf = api.call("POST", data + "shelves", {"title": "Shelf", "folder_id": folder["id"]})
    folders = data + "folders/" + folder["id"]
    shelves = data + "shelves/" + shelf["id"]
    verify(folder["shelf_id"] is None and folder["parent_id"] is None, "Fresh optional references must be null")
    link = indexer.call("PATCH", folders, {"shelf_id": shelf["id"]})
    verify(link == {"id": folder["id"], "shelf_id": shelf["id"]} and indexer.call("GET", folders) == link,
           "Indexer did not receive the permitted reference field")
    blocked = indexer.call("GET", shelves, expect=(403,))
    verify(blocked["error"]["code"] == "forbidden", "Knowing the parent UUID exposed its fields")
    folder = api.call("PATCH", folders, {"parent_id": folder["id"]})
    verify(folder["shelf_id"] == shelf["id"] and folder["parent_id"] == folder["id"] and
           shelf["folder_id"] == folder["id"], "Cycle edges were not created")
    failures = {}
    for name, endpoint in (("folder", folders), ("shelf", shelves)):
        refused = api.call("DELETE", endpoint, expect=(409,))
        failures[name] = refused["error"]["code"]
        verify(failures[name] == "constraint_conflict", "Expected a restrictive reference conflict")
        verify(api.call("GET", shelves) == shelf and api.call("GET", folders) == folder, "Failed delete changed cycle")
    # Clear just the cross-table link. A row's self-reference disappears in its own DELETE.
    shelf = api.call("PATCH", shelves, {"folder_id": None})
    verify(shelf["folder_id"] is None, "Cycle release failed")
    api.call("DELETE", folders)
    verify(api.call("GET", shelves) == shelf, "Deleting formerly referenced folder changed shelf")
    api.call("DELETE", shelves)
    for resource in ("shelves", "folders"):
        verify(api.call("GET", data + resource) == [], "Dangling records after cycle release")
    return {"created_cross_table_cycle": True, "created_self_reference": True, "restricted_deletes": failures,
            "parent_read_by_indexer": 403, "child_reference_visible_to_indexer": True, "released_one_edge": True, "self_referencing_row_deleted": True, "final_rows": 0}


def run(args, work):
    app = work / "release"
    with private_database_core(args.core) as src:
        project = Project(src.base, src.admin, "library-cycle")
        with closing(project.editor), closing(project.deploy):
            project.provision(definition())
            frozen = project.editor.call("POST", project.path + "/freeze", {})
            pid = project.path.rsplit("/", 1)[1]
            export(src.base, pid, project.editor.token, app)
            with closing(project.issue("role:librarian")) as librarian, closing(project.issue("role:indexer")) as indexer:
                native = exercise(librarian, indexer, project.path)
    install_laravel(args.php, args.composer, app, work / "composer-home", project=True)
    grants = work / "grants.json"
    tokens = {role: secrets.token_urlsafe(32) for role in ("librarian", "indexer")}
    private_json(grants, tokens)
    env = {**clean_env(), "NEXUS_PROJECT_DB": str(work / "live.sqlite"), "NEXUS_PROJECT_GRANTS_FILE": str(grants)}
    subprocess.run([args.php, "bin/init-project.php"], cwd=app, env=env, capture_output=True, check=True, timeout=15)
    with gateway(args.php, app, env) as base:
        with closing(Api(base, tokens["librarian"])) as librarian, closing(Api(base, tokens["indexer"])) as indexer:
            detached = exercise(librarian, indexer, project.path)
    verify(native == detached, "Native and Laravel cycle behavior differs")
    return {"status": "passed", "core_sha256": hashlib.sha256(Path(args.core).read_bytes()).hexdigest(),
            "definition_digest": frozen["digest"], "native": native, "detached": detached}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "php", "composer"):
        cli.add_argument("--"+name, required=True, type=executable)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    verify(os.getenv("COMPOSER_DISABLE_NETWORK") == "1" and os.getenv("COMPOSER_CACHE_DIR"),
           "Provide the populated local Composer cache and disable network access")
    signal.signal(signal.SIGTERM, interrupt)
    with TemporaryDirectory(prefix="nx-related-cycles-") as folder:
        report = json.dumps(run(args, Path(folder)), indent=2) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
