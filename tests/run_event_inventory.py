#!/usr/bin/env python3
"""Export a frozen event-ticket workflow and compare one 64-bit reservation on PostgreSQL and detached Laravel."""
import argparse
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import sqlite3
import subprocess
import tempfile
from uuid import UUID

from local_client import Api, Project, local_address
from php_catalog_fixture import install_laravel
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_laravel_inventory import export, init
from run_php_fpm_catalog import fpm_catalog_app
from run_queue_recovery import local_docker
from run_standalone_catalog import private_json

OPENING = (1 << 31) + 3
BATCH = OPENING - 2
OPERATION = "issue_passes"
SPEC = {
    "resources": [
        {"name": "performances", "fields": [
            {"name": "unclaimed", "type": "integer", "required": True},
            {"name": "venue_code", "type": "text", "required": True}]},
        {"name": "tickets", "fields": [
            {"name": "performance_id", "type": "uuid", "references": "performances", "required": True},
            {"name": "admissions", "type": "integer", "required": True}]}],
    "workflows": {OPERATION: {
        "inputs": {"show": "uuid", "batch_size": "positive_integer"},
        "steps": [
            {"name": "claim_capacity", "op": "update", "resource": "performances",
             "id": "$in.show", "take": {"unclaimed": "$in.batch_size"}},
            {"name": "issue_ticket", "op": "insert", "resource": "tickets",
             "set": {"performance_id": "$step.claim_capacity", "admissions": "$in.batch_size"}}]}},
    "policies": {role: {"performances": {"methods": ["GET"], "fields": ["unclaimed"], "match": {"venue_code": venue}}}
                 for role, venue in (("broadcast", "online"), ("auditorium", "hall"))}}


def buy(client, route, show, quantity, retry_key):
    result = client.call("POST", route, {"show": show, "batch_size": quantity},
                         headers={"Idempotency-Key": retry_key}, expect=(200,))
    steps = result["steps"]
    verify(set(result) == {"steps"} and set(steps) == {"claim_capacity", "issue_ticket"}
           and steps["claim_capacity"] == show and str(UUID(steps["issue_ticket"])) == steps["issue_ticket"],
           "Renamed workflow steps did not return the expected IDs")
    return steps["issue_ticket"]


def prepare(core, directory, work):
    with private_database_core(core) as source, ExitStack() as clients:
        project = Project(source.base, source.admin, "independent-event-tickets")
        clients.callback(project.editor.close)
        clients.callback(project.deploy.close)
        project.provision(SPEC)
        revision = project.editor.call("POST", project.path + "/freeze", {})
        project_id = project.path.rsplit("/", 1)[1]
        scopes = {alias: clients.enter_context(closing(project.issue("role:" + role))).token
                  for alias, role in (("online_batch", "broadcast"), ("box_office", "auditorium"))}
        show, hall = [project.editor.call("POST", project.data("performances"),
                                          {"venue_code": venue, "unclaimed": n})["id"]
                      for venue, n in (("online", OPENING), ("hall", 5))]
        config = work / "source-views.json"
        private_json(config, scopes)
        export(source.base, project_id, project.editor.token, config, directory, workflow=OPERATION)
        config.unlink()
        path = project.path + "/operations/" + OPERATION
        retry_key = "virtual-ticket-batch"
        with closing(project.issue("operation:" + OPERATION)) as issuer:
            ticket = buy(issuer, path, show, BATCH, retry_key)
            verify(ticket == buy(issuer, path, show, BATCH, retry_key), "Native replay returned a different ticket")
        native_row = project.editor.call("GET", project.data("tickets", ticket))
        verify(native_row == {"id": ticket, "performance_id": show, "admissions": BATCH},
               "Native ticket or foreign-key data differs")
        verify(project.editor.call("GET", project.data("performances", show))["unclaimed"] == 2
               and project.editor.call("GET", project.data("performances", hall))["unclaimed"] == 5,
               "Native operation changed an incorrect balance")
    verify(source.process.poll() is not None, "Source API is still running")
    with socket.socket() as sock:
        sock.settimeout(1)
        verify(sock.connect_ex(local_address(source.base)) != 0, "Source API still accepts connections")
    verify(not subprocess.check_output([*local_docker(), "ps", "--all", "--quiet", "--filter", "id=" + source.container],
                                       timeout=10).strip(), "Disposable PostgreSQL container was retained")
    return show, hall, path, retry_key, revision["digest"]


def run(args):
    if os.geteuid() == 0:
        raise ValueError("Run this FPM test as an unprivileged Linux account")
    with tempfile.TemporaryDirectory(prefix="nx-event-inv-") as tmp:
        work = Path(tmp)
        app = work / "generated"
        show, hall, route, retry_key, digest = prepare(args.core, app, work)
        manifest = json.loads((app / "manifest.json").read_bytes())
        names = {"operation": OPERATION, "item_input": "show", "quantity_input": "batch_size",
                 "stock_resource": "performances", "stock_field": "unclaimed",
                 "take_step": "claim_capacity", "insert_step": "issue_ticket"}
        verify(all(manifest[k] == v for k, v in names.items()) and manifest["definition_digest"] == digest
               and manifest["scopes"] == ["box_office", "online_batch"], "Incorrect compiled event bindings")
        framework = install_laravel(args.php, args.composer, app, work / "composer", inventory=True)["framework"]
        state = work / "state.sqlite"
        init(args.php, app, state)
        grants = work / "offline-buyer.json"
        token = secrets.token_urlsafe(32)
        private_json(grants, {"distributor": {"token": token, "scope": "online_batch"}})
        with fpm_catalog_app(args.fpm, args.nginx, app, grants, work / "gateway", inventory_db=state) as gw:
            with closing(Api(gw.base, token)) as purchaser:
                ticket = buy(purchaser, route, show, BATCH, retry_key)
                verify(ticket == buy(purchaser, route, show, BATCH, retry_key), "Detached ticket replay differs")
                response = purchaser.call("POST", route, {"show": hall, "batch_size": 1},
                                          headers={"Idempotency-Key": "hall-ticket"}, expect=(409,))
                verify(response["error"]["code"] == "condition_failed", "Cross-venue ticket request was disclosed")
                purchaser.call("POST", route, {"book": show, "qty": 1},
                               headers={"Idempotency-Key": "wrong-arguments"}, expect=(400,))
        with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)) as db:
            verify(db.execute("SELECT id,item_id,quantity,principal,scope FROM reservations").fetchall() ==
                   [(ticket, show, BATCH, "distributor", "online_batch")], "Detached ticket ledger differs")
            verify(dict(db.execute("SELECT id,units FROM inventory")) == {show: 2, hall: 5}
                   and db.execute("SELECT count(*) FROM receipts").fetchone() == (1,)
                   and not db.execute("PRAGMA foreign_key_check").fetchall(), "Detached balances or receipts differ")
    return {"status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
            "core_sha256": hashlib.sha256(Path(args.core).read_bytes()).hexdigest(), "framework": framework,
            "compiled_names": names, "source_database_removed": True, "opening_units": OPENING, "quantity": BATCH,
            "native_and_detached_units_left": 2, "other_venue_units": 5, "wrong_input_http": 400,
            "other_venue_http": 409, "source_and_detached_receipts_replayed": True, "reservation_and_receipt_count": 1}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "php", "composer", "fpm", "nginx"):
        cli.add_argument("--" + name, type=executable, required=True)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    raw = json.dumps(run(args), indent=2) + "\n"
    if args.output:
        args.output.write_text(raw)
    print(raw, end="")
