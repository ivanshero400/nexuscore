#!/usr/bin/env python3
"""Compare scoped one-hop queries through native HTTP and an independently exported Laravel service."""

import argparse
from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
from tempfile import TemporaryDirectory

from local_client import Api, Project
from php_catalog_fixture import install_laravel
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_laravel_project_export import EXAMPLES, export, gateway
from run_queue_recovery import local_docker
from run_standalone_catalog import private_json
from run_standalone_flask import clean_env, inspect_bundle
from run_standalone_php_catalog import publish_example


SPEC = EXAMPLES / "publisher-joins.json"
ROLES = ("catalog", "east", "west", "limited")
PUBLISHER = {"via": "publisher_id", "fields": ["name"]}
DISTRIBUTOR = {"via": "distributor_id", "fields": ["name"]}
QUERY = {"resource": "books", "fields": ["title"], "include": [PUBLISHER, DISTRIBUTOR]}
PUBLIC = {"name": "Coast Press"}
INTERNAL = {"name": "Inland Press"}


def item(title, publisher, distributor):
    return {"data": {"title": title}, "related": {"publisher_id": publisher, "distributor_id": distributor}}


EAST = [item("Atlas", PUBLIC, None), item("Beacon", None, PUBLIC), item("Map", PUBLIC, None)]
WEST = [item("Index", INTERNAL, None), item("Notes", None, INTERNAL)]


class JoinedReads:
    def __init__(self, path, grants):
        self.path = path
        self.grants = grants
        self.orders = {}
        self.outcomes = {}
        self.cursor = None
        self.requests = 0

    def seed(self, base):
        def add(role, resource, row):
            with closing(Api(base, self.grants[role])) as api:
                return api.call("POST", self.path + "/data/" + resource, row)["id"]

        coast = add("catalog", "publishers", {**PUBLIC, "listed": True})
        inland = add("catalog", "publishers", {**INTERNAL, "listed": False})
        for name, role, copies, publisher, distributor in (
            ("Atlas", "east", 5, coast, inland),
            ("Beacon", "east", 10, inland, coast),
            ("Index", "west", 4, inland, coast),
            ("Map", "east", None, coast, None),
            ("Notes", "west", 1, coast, inland),
        ):
            self.orders[name] = add(role, "books", {"title": name, "copies": copies, "publisher_id": publisher,
                                                   "distributor_id": distributor})

    def request(self, base, role, body):
        self.requests += 1
        with closing(Api(base, self.grants[role])) as api:
            status, raw = api.raw("POST", self.path + "/query", body)
        return status, json.loads(raw)

    def check_page(self, base, label, role, query, rows, *, more=False):
        status, reply = self.request(base, role, query)
        expected_keys = {"items", "next_cursor"} if more else {"items"}
        verify(status == 200 and set(reply) == expected_keys, f"{label}: expected page, got HTTP {status} {set(reply)}")
        ordered = sorted(rows, key=lambda row: self.orders[row["data"]["title"]])
        verify(json.dumps(reply["items"], sort_keys=True) == json.dumps(ordered, sort_keys=True),
               f"{label}: wrong projections, row visibility, join or order")
        # IDs are generated independently in each database. Compare normalized membership across implementations
        # after checking actual order against that database's canonical record IDs.
        self.outcomes[label] = sorted(reply["items"], key=lambda row: row["data"]["title"])
        return reply.get("next_cursor")

    def rejected(self, base, label, role, query, status, code):
        actual, payload = self.request(base, role, query)
        observed = (actual, payload.get("error", {}).get("code"))
        verify(observed == (status, code), f"{label}: expected {(status, code)}, received {observed}")
        verify("items" not in payload and "next_cursor" not in payload, f"{label}: partial page on refusal")
        self.outcomes[label] = list(observed)

    def first(self, base):
        self.check_page(base, "east_single_hop", "east", QUERY, EAST)
        self.check_page(base, "west_single_hop", "west", QUERY, WEST)
        only_titles = {"resource": "books", "fields": ["title"]}
        self.check_page(base, "limited_base_only", "limited", only_titles, [{"data": r["data"]} for r in EAST])
        self.check_page(base, "default_operator", "east", {**QUERY, "where": [{"field": "title", "value": "Atlas"}]}, EAST[:1])
        self.check_page(base, "int_range", "east", {**QUERY, "where": [{"field": "copies", "op": "gt", "value": 5}]}, EAST[1:2])
        self.check_page(base, "null_filter", "east", {**QUERY, "where": [{"field": "copies", "value": None}]}, EAST[2:])
        reject_parent = {**PUBLISHER, "where": [{"field": "name", "op": "ne", "value": PUBLIC["name"]}]}
        self.check_page(base, "independent_parent_filter", "east", {**QUERY, "include": [reject_parent, DISTRIBUTOR]},
                        [item(r["data"]["title"], None, r["related"]["distributor_id"]) for r in EAST])
        nullable_branch = {"via": "publisher_id", "fields": ["branch"]}
        self.check_page(base, "all_null_parent_projection", "east", {**QUERY, "include": [nullable_branch]},
                        [{"data": r["data"], "related": {"publisher_id": {"branch": None} if r["related"]["publisher_id"] else None}}
                         for r in EAST])
        for label, query in (("unknown_query_key", {**QUERY, "unrecognized": True}),
                             ("object_where_include_array_required", {**QUERY, "include": PUBLISHER}),
                             ("wrong_filter_op_type", {**QUERY, "where": [{"field": "copies", "op": 7, "value": 1}]})):
            self.rejected(base, label, "east", query, 400, "invalid_request")
        for label, role, fields in [
            ("no_parent_read", "limited", {"include": [PUBLISHER]}),
            ("no_base_read", "catalog", {}),
            ("base_private_field", "east", {"fields": ["title", "memo"]}),
            ("parent_private_field", "east", {"include": [{**PUBLISHER, "fields": ["office"]}]}),
            ("private_parent_filter", "east", {"include": [{**PUBLISHER, "where": [{"field":"office", "value":"headquarters"}]}]}),
            ("hidden_parent_predicate_field", "east", {"include": [{**PUBLISHER, "fields": ["listed"]}]}),
            ("hidden_seller_filter", "west", {"where": [{"field": "seller", "value": "west"}]}),
            ("ungranted_reference", "limited", {"include": [DISTRIBUTOR]}),
            ("repeated_include", "east", {"include": [PUBLISHER, PUBLISHER]}),
            ("nonreference_include", "west", {"include": [{"via": "title", "fields": ["name"]}]}),
            ("invalid_limit", "east", {"limit": 101}),
            ("repeated_projection", "east", {"fields": ["title", "title"]}),
            ("null_inequality", "east", {"where": [{"field": "copies", "op": "gte", "value": None}]}),
            ("integer_type_confusion", "east", {"where": [{"field": "copies", "value": True}]}),
        ]:
            denied = label in ("no_base_read", "no_parent_read")
            self.rejected(base, label, role, {**QUERY, **fields}, 403 if denied else 400,
                          "forbidden" if denied else "invalid_input")

        short = {**QUERY, "limit": 1}
        ordered = sorted(EAST, key=lambda row: self.orders[row["data"]["title"]])
        self.cursor = self.check_page(base, "first_page", "east", short, ordered[:1], more=True)
        verify(isinstance(self.cursor, str) and self.cursor and not any(uid in self.cursor for uid in self.orders.values()),
               "Expected an opaque continuation")
        del self.outcomes["first_page"]  # First page may name different records across independent UUID allocations.
        for label, role, change in (("cursor_wrong_role", "west", {}), ("cursor_new_limit", "east", {"limit": 2}),
                                    ("cursor_new_fields", "east", {"fields": ["copies"]})):
            self.rejected(base, label, role, {**short, "cursor": self.cursor, **change}, 400, "invalid_cursor")

    def second(self, base):
        ordered = sorted(EAST, key=lambda row: self.orders[row["data"]["title"]])
        short = {**QUERY, "limit": 1}
        token = self.cursor
        for i in (1, 2):
            token = self.check_page(base, f"page_{i+1}", "east", {**short, "cursor": token}, ordered[i:i+1], more=i == 1)
            del self.outcomes[f"page_{i+1}"]
        self.outcomes["complete_cursor_traversal"] = sorted(EAST, key=lambda row: row["data"]["title"])
        self.check_page(base, "after_restart_east", "east", QUERY, EAST)
        self.check_page(base, "after_restart_west", "west", QUERY, WEST)
        self.rejected(base, "after_restart_parent_denied", "limited", QUERY, 403, "forbidden")


def run(args, work):
    verify(os.environ.get("COMPOSER_DISABLE_NETWORK") == "1" and os.environ.get("COMPOSER_CACHE_DIR"),
           "Use the populated private Composer cache with network disabled")
    pristine = work / "pristine"
    with private_database_core(args.core) as src, ExitStack() as clients:
        project = Project(src.base, src.admin, "scoped-joins")
        clients.callback(project.editor.close)
        clients.callback(project.deploy.close)
        project.provision(json.loads(SPEC.read_bytes()))
        frozen = project.editor.call("POST", project.path + "/freeze", {})
        grants = {role: clients.enter_context(closing(project.issue("role:" + role))).token for role in ROLES}
        native = JoinedReads(project.path, grants)
        native.seed(src.base)
        native.first(src.base)
        native.second(src.base)
        export(src.base, project.path.rsplit("/",1)[1], project.editor.token, pristine)
        files = inspect_bundle(pristine, [src.admin, project.editor.token, *grants.values(), *native.orders.values()],
                               entrypoint="public/index.php")
    verify(src.process.poll() is not None and not subprocess.check_output(
        [*local_docker(), "ps", "--all", "--quiet", "--filter", "id=" + src.container], timeout=10).strip(),
        "Native API or source PostgreSQL survived shutdown")

    app = work / "laravel"
    shutil.copytree(pristine, app)
    framework = install_laravel(args.php, args.composer, app, work / "composer-home", project=True)
    grants_path = work / "grants.json"
    fresh = {role: secrets.token_urlsafe(32) for role in ROLES}
    private_json(grants_path, fresh)
    env = {**clean_env(), "NEXUS_PROJECT_GRANTS_FILE": str(grants_path), "NEXUS_PROJECT_DB": str(work / "store.sqlite")}
    subprocess.run([args.php, "bin/init-project.php"], env=env, cwd=app, check=True, capture_output=True, timeout=15)
    target = JoinedReads(project.path, fresh)
    with gateway(args.php, app, env) as base:
        target.seed(base)
        target.first(base)
    before_restart = target.requests
    with gateway(args.php, app, env) as base:
        target.second(base)
    verify(target.requests == native.requests, "Query comparison incomplete")
    verify(target.outcomes == native.outcomes, "Differing native and detached query responses")
    if args.example_out:
        publish_example(pristine, args.example_out)
    return {"status": "passed", "core_sha256": hashlib.sha256(Path(args.core).read_bytes()).hexdigest(),
            "definition_digest": frozen["digest"], "spec_file_sha256": hashlib.sha256(SPEC.read_bytes()).hexdigest(),
            "native_source_and_database_removed": True, "separate_laravel_process_resumed_cursor": True,
            "query_calls_per_backend": target.requests, "after_restart": target.requests - before_restart,
            "normalized_outcomes": target.outcomes,
            "generated_file_sha256": files, "framework": framework}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "php", "composer"):
        cli.add_argument("--" + name, type=executable, required=True)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--example-out", type=Path)
    args = cli.parse_args()
    if args.example_out:
        verify(not os.path.lexists(args.example_out), "Choose a new directory for the example")
    signal.signal(signal.SIGTERM, interrupt)
    with TemporaryDirectory(prefix="nx-joined-read-") as tmp:
        encoded = json.dumps(run(args, Path(tmp)), indent=2) + "\n"
    if args.output:
        args.output.write_text(encoded)
    print(encoded, end="")
