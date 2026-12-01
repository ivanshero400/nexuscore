#!/usr/bin/env python3
"""Compare a private logical restore against the trusted capture receipts of two stock projects."""

import argparse
from contextlib import closing
from dataclasses import dataclass
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from recovery import approved_source_keys, cmd, ROOT
from recovery_trust import require
from run_laravel_inventory import completed, denied, SPEC, WORKFLOW
from run_queue_recovery import executable, interrupt
from run_restored_sessions import await_http, run_private_restore
from run_standalone_catalog import private_json
from run_standalone_flask import clean_env


@dataclass
class Shop:
    project: str
    editor: str
    operation: str
    catalog: str
    item: str
    schema: dict
    deploy: str

    @property
    def path(self):
        return "/v1/projects/" + self.project

    def balance(self, api):
        return api.call("GET", self.path + "/data/books/" + self.item, self.editor)["available"]

    def fence(self, api):
        return api.call("GET", self.path + "/write-fence", self.editor)

    def acquire(self, api):
        observed = self.fence(api)
        require(observed["active"] is False, "Expected an unfenced fixture project")
        return api.call("PUT", self.path + "/write-fence", self.editor, {
            "expected_generation": observed["generation"], "active": True,
            "definition_version": self.schema["version"], "definition_digest": self.schema["digest"]})

    def reserve(self, api, quantity, key):
        raw = json.dumps({"book": self.item, "qty": quantity}).encode()
        status, reply = api.raw("POST", self.path + "/operations/" + WORKFLOW, self.operation, raw,
                                headers={"Idempotency-Key": key})
        return status, json.loads(reply)


def provision(api, admin, label, units):
    p = api.call("POST", "/v1/projects", admin, {"name": "book-handoff-restore-" + label})
    path = "/v1/projects/" + p["id"]
    def issue(role):
        return api.call("POST", path + "/keys", p["key"], {"role": role})["key"]
    schema = api.call("POST", path + "/schema", p["key"], {"base_version": 0, "spec": json.loads(SPEC.read_bytes())})
    api.call("POST", path + "/freeze", p["key"], {})
    item = api.call("POST", path + "/data/books", p["key"], {"available": units, "shop": "east"})["id"]
    return Shop(p["id"], p["key"], issue("operation:" + WORKFLOW), issue("role:east"), item, schema, p["deploy_key"])


def export_handoff(api, shop, balance, *, previous=None):
    """Run the regular CLI. Its read-only loopback relay enters the private API through docker exec."""
    current = shop.acquire(api) if previous is None else shop.fence(api)
    allowed = {shop.path + route for route in ("/keys", "/schema", "/catalog/books/snapshot", "/write-fence",
                                                "/write-fence/continuity")}

    class Relay(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            key = self.headers.get("Authorization", "").removeprefix("Bearer ")
            if urlsplit(self.path).path not in allowed or key not in (shop.editor, shop.catalog):
                self.send_error(403)
                return
            status, raw = api.raw("GET", self.path, key)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with HTTPServer(("127.0.0.1", 0), Relay) as relay, tempfile.TemporaryDirectory() as tmp:
        serving = threading.Thread(target=relay.serve_forever)
        serving.start()
        try:
            directory = Path(tmp)
            sources, bundle = directory / "scopes.json", directory / "stock"
            private_json(sources, {"east": shop.catalog})
            flags = ["--fence-generation", str(current["generation"]), "--fence-id", current["fence_id"]]
            if previous is not None:
                predecessor = directory / "previous.json"
                private_json(predecessor, previous)
                flags += ["--previous-handoff", predecessor]
            process = subprocess.run([sys.executable, "-B", ROOT / "sdk/standalone/export_inventory.py",
                                      "--url", f"http://127.0.0.1:{relay.server_port}", "--project-id", shop.project,
                                      "--workflow", WORKFLOW, "--sources-file", sources, "--out", bundle,
                                      *flags],
                                     env={**clean_env(), "NEXUS_PROJECT_KEY": shop.editor},
                                     capture_output=True, timeout=25)
            require(process.returncode == 0, "Real source exporter failed during the private recovery drill")
            handoff = json.loads((bundle / "handoff.json").read_bytes())
            seed = bundle / "seed.sqlite"
            require(handoff["seed_sha256"] == hashlib.sha256(seed.read_bytes()).hexdigest(),
                    "Captured handoff did not bind the exported opening database")
            with closing(sqlite3.connect(seed.as_uri() + "?mode=ro", uri=True)) as db:
                require(db.execute("SELECT id,scope,units FROM inventory").fetchall() == [(shop.item, "east", balance)],
                        "Exported balance differed from the acknowledged source")
            return handoff
        finally:
            relay.shutdown()
            serving.join(5)


def missing_resource_trial(recovered, shop, handoff, inventory, backup, restore):
    # Change only the disposable recovered database. Renaming keeps all rows, foreign keys and triggers.
    database = recovered.database_container
    require(database == recovered.recovery_project + "-db-1" and database.startswith("nexus-restore-"),
            "The missing-table fixture requires an isolated recovery database")
    args = ["docker", "exec", "-i", "--user", "postgres", database, "psql", "-X", "-qAt",
            "--set", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "nx_" + shop.project]
    cmd(args, data=b"ALTER TABLE app.r_books RENAME TO r_saved_books;")
    try:
        detail = cmd(args, data=b"""
            SELECT (SELECT available FROM app.r_saved_books),
                   (SELECT count(*) FROM pg_trigger
                    WHERE tgname='nexus_write_fence' AND tgenabled='O'
                      AND tgrelid IN ('app.r_saved_books'::regclass,'app.r_reservations'::regclass,'nexus.state'::regclass)),
                   to_regclass('app.r_books') IS NULL;
        """).stdout.strip()
        require(detail == b"15|3|t", "Fixture did not preserve stock and active guards on the surviving tables")
        damaged = backup(recovered)
        return restore(inventory, handoffs=handoff, expect_handoff_refusal=True, snapshot=damaged)
    finally:
        cmd(args, data=b"ALTER TABLE app.r_saved_books RENAME TO r_books;")


def scenario(src, admin, backup, restore):
    a = provision(src, admin, "a", 19)
    b = provision(src, admin, "b", 23)
    a_key = str(uuid4())
    a_sale = completed(a.reserve(src, 4, a_key), a.item)
    completed(b.reserve(src, 3, str(uuid4())), b.item)
    a_proof = export_handoff(src, a, 15)
    require((a.balance(src), b.balance(src)) == (15, 20), "Unexpected snapshot balances")
    backup()

    completed(b.reserve(src, 5, str(uuid4())), b.item)
    b_proof = export_handoff(src, b, 15)
    roles = ("editor", "operation:" + WORKFLOW)
    retained_a = approved_source_keys(src, a.path, a.editor, *roles)
    retained_b = approved_source_keys(src, b.path, b.editor, *roles)
    refusal = restore(retained_a + retained_b, handoffs=[a_proof, b_proof], expect_handoff_refusal=True)

    # This second isolated drill authorizes only A's exported writer history and B's editor for inspection.
    recovered = restore(retained_a + [key for key in retained_b if key["role"] == "editor"], handoffs=a_proof)
    for phase in ("after_restore", "after_restart"):
        if phase == "after_restart":
            cmd(["docker", "restart", recovered.container])
            await_http(recovered)
        require(recovered.call("GET", "/healthz") == {"status": "ok"}, "Recovered service failed its health check")
        require(a.fence(recovered) == a.fence(src) and a.balance(recovered) == 15,
                "Restored frozen stock diverged from A's source")
        require(completed(a.reserve(recovered, 4, a_key), a.item) == a_sale,
                "Historical committed reservation failed replay")
        denied(a.reserve(recovered, 1, str(uuid4())), 409, "project_write_fenced")
        require(len(recovered.call("GET", a.path + "/data/reservations", a.editor)) == 1 and a.balance(recovered) == 15,
                "Restored A admitted a new sale or lost its original receipt")
    require(b.fence(recovered)["active"] is False and b.fence(recovered)["generation"] == 0 and b.balance(recovered) == 20,
            "Restored B did not expose its historical snapshot to the recovery editor")
    denied(b.reserve(recovered, 1, str(uuid4())), 403, "forbidden")
    branch = b.acquire(recovered)
    require(branch["active"] is True and b.balance(recovered) == 20,
            "Could not independently hold B at its earlier balance on the isolated cluster")
    require(branch["generation"] == b_proof["generation"] and branch["definition_digest"] == b_proof["definition_digest"]
            and branch["definition_version"] == b_proof["definition_version"] and branch["fence_id"] != b_proof["fence_id"],
            "An independent acquisition should have a new ID on the same generation and definition")
    branch_catalog = recovered.call("POST", b.path + "/keys", b.editor, {"role": "role:east"})["key"]
    def snapshot(api, key, state, status=200):
        query = urlencode({"fence_generation": state["generation"], "fence_id": state["fence_id"]})
        return api.call("GET", b.path + "/catalog/books/snapshot?" + query, key, expected=status)
    require(snapshot(recovered, branch_catalog, b_proof, 409)["error"]["code"] == "fence_conflict",
            "A scoped capture accepted another branch's fence identity")
    for instance, catalog, state, units in ((recovered, branch_catalog, branch, 20), (src, b.catalog, b_proof, 15)):
        observed = snapshot(instance, catalog, state)
        require(observed["write_fence"] == {"generation": state["generation"], "fence_id": state["fence_id"]} and
                observed["rows"] == [{"id": b.item, "available": units}], "Incorrect branch-specific stock capture")
    wrong_release = {"active": False, "expected_generation": branch["generation"], "fence_id": b_proof["fence_id"],
                     "definition_digest": branch["definition_digest"], "definition_version": branch["definition_version"]}
    refusal_body = recovered.call("PUT", b.path + "/write-fence", b.editor, wrong_release, expected=409)
    require(refusal_body["error"]["code"] == "fence_conflict" and b.fence(recovered) == branch,
            "A stale cross-branch release changed the independently held tenant")
    branch_dump = backup(recovered)
    fork_refusal = restore(retained_a, handoffs=[a_proof, b_proof], expect_handoff_refusal=True, snapshot=branch_dump)
    missing = missing_resource_trial(recovered, a, a_proof, retained_a, backup, restore)
    require(a.balance(src) == 15 and len(src.call("GET", a.path + "/data/reservations", a.editor)) == 1
            and b.balance(src) == 15 and b.fence(src)["active"] is True, "Original source changed during recovery")
    return {"status": "passed", "official_restore_attempts": 4, "official_backups": 3, "handoff_files": "generated by export_inventory.py with scoped native HTTP reads",
            "snapshot_units": {"a": 15, "b": 20}, "captured_units": {"a": 15, "b": 15},
            "a_snapshot_active_generation": a_proof["generation"], "b_snapshot_generation": 0,
            "b_later_active_generation": b_proof["generation"], "multi_project_mismatch": refusal,
            "matching_a_restore": {"restored_units": a.balance(recovered), "health_http": 200, "read_http": 200,
                                   "new_operation_http": 409, "new_operation_code": "project_write_fenced",
                                   "existing_receipt_replayed_after_api_restart": True, "reservation_rows": 1},
            "same_generation_cross_branch": {"same_definition": True, "distinct_activation_ids": True,
                                             "stale_release_http": 409, "stale_scoped_capture_http": 409,
                                             "matching_capture_units": {"original": 15, "fork": 20},
                                             "old_handoff_restore": fork_refusal},
            "missing_declared_resource": {"missing_resource": "books", "surviving_guarded_tables": 3,
                                          "original_source_units": a.balance(src), "snapshot_stock_rows_preserved": 1,
                                          "matching_handoff_refused": missing},
            "separate_b_recovery": {"historical_units": b.balance(recovered), "old_operation_key_http": 403,
                                    "editor_acquired_independent_hold": True, "current_source_units": b.balance(src)}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--ops-dir", type=Path, default=ROOT / "ops")
    parser.add_argument("--go", default="go")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run_private_restore(args.core, args.ops_dir.resolve(), args.go, scenario)
    report = json.dumps(result, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
