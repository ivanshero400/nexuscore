#!/usr/bin/env python3
"""Interrupt a signed module update on a disposable two-project PostgreSQL cluster."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import http.client
import json
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier
import time

from local_client import Api, Project, local_address
from receipt_commit_interruption import interrupt_receipt_commit, pending_receipt_gate
from release_recovery import audit, receipt, sign
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_function_rollout import invoke
from run_worker_recovery import wasm_fixtures
from validation_interruption import interrupt_validation, validation_launcher


def send_envelope(origin, project, wire):
    with closing(http.client.HTTPConnection(*local_address(origin), timeout=10)) as connection:
        connection.request("POST", project.path + "/releases", body=wire,
                           headers={"Authorization": "Bearer " + project.deploy.token, "Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status, json.loads(response.read())


def lookup(client, path, digest, version=None):
    status, raw, headers = client.raw_with_headers("GET", path + "/releases/" + digest)
    body = json.loads(raw)
    verify(headers.get("Cache-Control") == "no-store", "Receipt response allowed caching")
    if version is None:
        verify(status == 404 and body.get("error", {}).get("code") == "release_receipt_not_found",
               f"Expected an absent committed receipt, got HTTP {status}")
    else:
        verify(status == 200 and body == {"sha256": digest, "version": version},
               f"Expected an exact receipt for version {version}, got HTTP {status}")
    return status


def exercise(fixture, core, launcher, signer, private, directory):
    with ExitStack() as clients:
        def keep(client):
            return clients.enter_context(closing(client))

        peer, peer_process = fixture.start_replica()
        spec = {"resources": [{"name": "books", "fields": [{"name": "title", "type": "text", "required": True}]}],
                "functions": {"quote": {"arity": 1, "expression": "arg0 + 1"}}}
        primary, neighbour = (Project(peer, fixture.admin, label) for label in ("signed-module", "unchanged-project"))
        snapshots = []
        for project in (primary, neighbour):
            keep(project.editor)
            keep(project.deploy)
            project.provision(spec)
            row = project.editor.call("POST", project.data("books"), {"title": "Original"})
            state = project.editor.call("POST", project.path + "/freeze", {})
            snapshots.append((row, state, project.editor.call("GET", project.path + "/versions"),
                              audit(project.editor, project), keep(project.issue("function:quote"))))
        row, initial, history, events, scoped = snapshots[0]
        target = deepcopy(initial["spec"])
        module = wasm_fixtures()["double"]
        target["functions"]["quote"] = module
        target["resources"][0]["fields"].append({"name": "edition", "type": "text"})
        plan = primary.editor.call("POST", primary.path + "/schema/plan",
                                   {"spec": target, "base_version": initial["version"]})
        project_id = primary.path.split("/")[-1]
        env = sign(signer, private, directory, "candidate", project_id, initial, target)
        wire = (directory / "candidate.signed.json").read_bytes()
        digest = env["sha256"]
        frozen_version = initial["version"]
        next_version = frozen_version + 1
        receipt_before = lookup(primary.deploy, primary.path, digest)

        def unchanged(project, snapshot):
            old_row, old, versions, counters, caller = snapshot
            verify(project.editor.call("GET", project.path + "/schema") == old
                   and project.editor.call("GET", project.path + "/versions") == versions
                   and project.editor.call("GET", project.data("books")) == [old_row], "Uncommitted changes escaped")
            now = audit(project.editor, project)
            for event in ("release.applied", "schema.applied"):
                verify(now[event] == counters[event], f"Unexpected audit event {event}")
            verified_call(peer, project, caller, old["version"], "8")

        def old_state_after_disconnect():
            unchanged(primary, snapshots[0])
            unchanged(neighbour, snapshots[1])
            status, _ = primary.editor.raw("GET", primary.data("books", fields="edition"))
            verify(status == 400, f"Proposed column became accessible before commit, HTTP {status}")
            return {"receipt_http": lookup(primary.deploy, primary.path, digest), "version": frozen_version,
                    "proposed_field_http": status, "new_history_rows": 0, "old_function_result": "8"}

        interrupted = interrupt_validation(launcher, core, fixture.process,
                                           lambda: send_envelope(fixture.base, primary, wire), module)
        verify(interrupted["worker_exited_before_eof"] and interrupted["worker_signal"] == "SIGKILL"
               and interrupted["worker_reaped"] and not interrupted["worker_cleanup_sigkill"]
               and interrupted["client_http_status"] is None and interrupted["client_transport_exception"],
               "Interrupted validator or release client did not have the expected exit")
        interrupted["survivor"] = old_state_after_disconnect()

        second, issuer = fixture.start_replica()
        before_commit = interrupt_receipt_commit(fixture, project_id, core, issuer,
                                                 lambda: send_envelope(second, primary, wire),
                                                 lambda: lookup(primary.deploy, primary.path, digest))
        before_commit["survivor"] = old_state_after_disconnect()

        replacement, _ = fixture.start_replica()
        gate = Barrier(2)

        def submit(origin):
            gate.wait(timeout=5)
            return send_envelope(origin, primary, wire)

        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=2) as pool:
            with pending_receipt_gate(fixture, project_id) as wait_for_insert:
                requests = [pool.submit(submit, origin) for origin in (peer, replacement)]
                wait_for_insert(requests[0])
                pending_status = lookup(primary.deploy, primary.path, digest)
                wait_for_insert(requests[0])
            replies = [request.result(timeout=10) for request in requests]
        concurrent_ms = round(1000 * (time.monotonic() - started), 3)
        copies = [r for r in replies if r[1].get("replayed") is True]
        installed = [r for r in replies if r[1].get("digest") == plan["digest"]]
        verify(len(copies) == len(installed) == 1 and installed[0][0] == 200 and
               installed[0][1]["version"] == next_version, "Identical retry did not install the planned version once")
        receipt(copies[0], next_version, "concurrent repeat")
        receipt(send_envelope(peer, primary, wire), next_version, "subsequent repeat")
        final = primary.editor.call("GET", primary.path + "/schema")
        versions = primary.editor.call("GET", primary.path + "/versions")
        verify(final == installed[0][1] and versions[1:] == history and versions[0]["digest"] == plan["digest"]
               and versions[0]["version"] == next_version, "Committed version history differs from signed plan")
        new_events = audit(primary.editor, primary)
        for event in ("release.applied", "schema.applied"):
            verify(new_events[event] == events[event] + 1, f"Unexpected number of {event} events")
        for origin in (peer, replacement):
            with closing(Api(origin, primary.deploy.token)) as deploy, closing(Api(origin)) as public:
                lookup(deploy, primary.path, digest, next_version)
                verify(public.call("GET", "/healthz") == {"status": "ok"}, "Replica failed readiness")
            verified_call(origin, primary, scoped, next_version, "14")
        current_row = primary.editor.call("GET", primary.data("books", row["id"]))
        verify(current_row == {**row, "edition": None}, "Unexpected physical row after release")
        changed = primary.editor.call("PATCH", primary.data("books", row["id"]), {"edition": "second"})
        verify(changed == {**row, "edition": "second"}, "New field did not accept its first write")
        lookup(neighbour.deploy, neighbour.path, digest)
        foreign = neighbour.deploy.raw("GET", primary.path + "/releases/" + digest)[0]
        verify(foreign == 403, "Another project's deployer could read a receipt")
        unchanged(neighbour, snapshots[1])
        verify(peer_process.poll() is None, "Surviving API process exited")
        return {"manifest_sha256": digest, "submitted_file_sha256": hashlib.sha256(wire).hexdigest(),
                "starting_version": frozen_version, "initial_receipt_http": receipt_before,
                "worker_input_interruption": interrupted, "receipt_insert_interruption": before_commit,
                "concurrent_retry": {"http_responses": [r[0] for r in replies], "including_gate_ms": concurrent_ms,
                                     "receipt_http_while_pending": pending_status,
                                     "applied": len(installed), "replayed": len(copies)},
                "final_receipt": {"version": next_version, "http_on_both_replicas": 200},
                "new_history_entries": len(versions)-len(history),
                "release_audit_increment": new_events["release.applied"]-events["release.applied"],
                "schema_audit_increment": new_events["schema.applied"]-events["schema.applied"],
                "result_for_7_after_update": "14", "persisted_original_rows": 1,
                "new_field_written": True, "neighbour_unchanged": True, "foreign_deploy_http": foreign}


def verified_call(origin, project, caller, version, value):
    status, header, data = invoke(origin, project.path + "/functions/quote", caller.token, 7)
    verify((status, header, data) == (200, str(version), {"result": value}), "Wrong function result or revision")


def run(core, worker, signer):
    started = datetime.now(timezone.utc).isoformat()
    with TemporaryDirectory(prefix="nx-release-", dir="/tmp") as tmp:
        directory = Path(tmp)
        private, public = directory / "release.key", directory / "release.pub"
        subprocess.run([signer, "keygen", "-private", private, "-public", public], check=True, timeout=10,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        launcher = validation_launcher(directory, worker)
        with private_database_core(core, worker_binary=str(launcher), release_public_key=public) as fixture:
            report = exercise(fixture, core, launcher, signer, private, directory)
            report["started_utc"] = started
            report["binary_sha256"] = {name: hashlib.sha256(Path(binary).read_bytes()).hexdigest()
                                       for name, binary in (("core", core), ("worker", worker), ("signer", signer))}
            return fixture.serialize_report(report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "worker", "signer"):
        parser.add_argument("--" + name, required=True, type=executable)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args.core, args.worker, args.signer)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
