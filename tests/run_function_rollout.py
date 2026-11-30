#!/usr/bin/env python3
"""Exercise a signed function rollout with bounded, overlapping HTTP calls on two local cores."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shlex
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from function_rollout_traffic import run_traffic
from local_client import Api, Project
from release_recovery import audit, receipt, release, sign
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_worker_recovery import wasm_fixtures


# Invoked only when this core's private Unix socket is armed. Stdin and argv pass
# unchanged into the real worker. The core still owns the child's one-second deadline.
GATE_CLIENT = """import os, socket, sys
gate, worker = sys.argv[1:3]
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
    s.settimeout(0.90)
    s.connect(gate)
    if s.recv(1) != b'G':
        sys.exit(1)
os.execv(worker, [worker, *sys.argv[3:]])
"""


def worker_shim(directory, worker):
    shim = directory / "worker"
    gate = shlex.quote(str(directory / "gate"))
    python = shlex.quote(sys.executable)
    worker = shlex.quote(str(worker))
    shim.write_text(f"""#!/bin/sh
gate={gate}-$PPID
if [ "$1" = "__isolated_worker" ] && [ -S "$gate" ]; then
    exec {python} -I -c {shlex.quote(GATE_CLIENT)} "$gate" {worker} "$@"
fi
exec {worker} "$@"
""", encoding="utf-8")
    shim.chmod(0o700)
    return shim


def invoke(base, path, token, arg):
    with closing(Api(base, token)) as client:
        status, raw, headers = client.raw_with_headers("POST", path, {"args": [str(arg)]})
        return status, headers.get("Nexus-Definition-Version"), json.loads(raw)


def expect_error(reply, status, code, phase):
    actual, body = reply
    observed = body.get("error", {}).get("code")
    verify((actual, observed) == (status, code), f"{phase}: observed HTTP {actual} {observed}, expected {status} {code}")
    return {"http": actual, "error": observed}


def exercise(fixture, peer, peer_process, directory, signer, private):
    project = Project(fixture.base, fixture.admin, "function-rollout")
    bases = [fixture.base, peer]
    processes = [fixture.process, peer_process]
    route = project.path + "/functions/quote"
    history_path = project.path + "/versions"
    schema_path = project.path + "/schema"
    spec = {"resources": [{"name": "marks", "fields": [{"name": "title", "type": "text"}]}],
            "functions": {"quote": {"arity": 1, "expression": "arg0 * 2"}}}
    with closing(project.editor), closing(project.deploy), closing(Api(peer, project.editor.token)) as peer_editor:
        project.provision(spec)
        row = project.editor.call("POST", project.data("marks"), {"title": "preserved"})
        scoped = project.issue("function:quote")
        token = scoped.token
        scoped.close()
        initial = project.editor.call("POST", project.path + "/freeze", {})
        initial_history = peer_editor.call("GET", history_path)
        initial_events = audit(peer_editor, project)
        old_version = initial["version"]
        new_version = old_version + 1
        target = deepcopy(initial["spec"])
        target["functions"]["quote"]["expression"] = "arg0 * 3"
        competing = deepcopy(target)
        competing["functions"]["double"] = wasm_fixtures()["double"]
        project_id = project.path.split("/")[-1]
        approved = sign(signer, private, directory, "formula", project_id, initial, target)
        wasm = sign(signer, private, directory, "wasm", project_id, initial, competing)
        plan = project.editor.call("POST", schema_path + "/plan", {"base_version": old_version, "spec": target})

        successful = []

        def check(phase, replica, reply, arg, multiplier, version):
            status, header, body = reply
            expected = str(arg * multiplier)
            verify(status == 200 and body == {"result": expected},
                   f"{phase} on {replica}: HTTP {status}, expected scalar result {expected}")
            successful.append({"phase": phase, "replica": replica, "arg": arg, "result": body["result"],
                               "http": status, "definition_version_header": header, "expected_version": version})

        check("equal-input-before", "A", invoke(bases[0], route, token, 0), 0, 2, old_version)
        with ThreadPoolExecutor(max_workers=2) as pool, ExitStack() as gates:
            listeners = []
            for process in processes:
                path = directory / f"gate-{process.pid}"
                listener = gates.enter_context(closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)))
                listener.bind(str(path))
                gates.callback(path.unlink, missing_ok=True)
                listener.listen(1)
                listener.settimeout(1)
                listeners.append((path, listener))
            held = [pool.submit(invoke, base, route, token, arg) for base, arg in zip(bases, (3, 7))]
            connections = []
            gates_started = time.monotonic()
            for path, listener in listeners:
                connection, _ = listener.accept()
                connections.append(gates.enter_context(closing(connection)))
                path.unlink()  # Later calls go straight to the worker even while this child remains held.
            both_ready = time.monotonic()
            busy = expect_error(release(bases[0], project, wasm), 429, "worker_busy", "Signed Wasm preflight")
            verify(peer_editor.call("GET", history_path) == initial_history and
                   peer_editor.call("GET", schema_path) == initial,
                   "A busy preflight unexpectedly changed the frozen definition")
            busy_call = invoke(bases[1], route, token, 0)
            expect_error((busy_call[0], busy_call[2]), 429, "worker_busy", "Busy invocation")
            submitted = time.monotonic()
            status, applied = release(bases[1], project, approved)
            acknowledged = time.monotonic()
            verify(status == 200 and applied["version"] == new_version and applied["digest"] == plan["digest"] and
                   applied["spec"] == target and applied["mode"] == "production", "Signed formula change failed")
            verify(not any(f.done() for f in held), "Old calls did not overlap the acknowledged release")
            connections[0].sendall(b"G")
            check("in-flight", "A", held[0].result(timeout=1), 3, 2, old_version)
            check("after-ack-while-B-held", "A", invoke(bases[0], route, token, 3), 3, 3, new_version)
            verify(not held[1].done(), "Second old call ended before a fresh call observed the change")
            newest = time.monotonic()
            connections[1].sendall(b"G")
            check("in-flight", "B", held[1].result(timeout=1), 7, 2, old_version)

        check("after-ack", "B", invoke(bases[1], route, token, 7), 7, 3, new_version)
        check("equal-input-after", "A", invoke(bases[0], route, token, 0), 0, 3, new_version)
        receipt(release(bases[0], project, approved), new_version, "signed change on other replica")
        stale = expect_error(release(bases[1], project, wasm), 409, "version_conflict", "Unreceipted Wasm retry")
        for base, editor, process in zip(bases, (project.editor, peer_editor), processes):
            history = editor.call("GET", history_path)
            verify(history[1:] == initial_history and
                   (history[0]["version"], history[0]["digest"]) == (new_version, applied["digest"]),
                   "History does not contain exactly the single effective release")
            verify(editor.call("GET", schema_path) == applied and editor.call("GET", project.data("marks")) == [row],
                   "Replaying the signed envelope changed the project or its original row")
            events = audit(editor, project)
            delta = {k: events[k] - initial_events[k] for k in ("schema.applied", "release.applied", "function.requested quote")}
            verify(delta == {"schema.applied": 1, "release.applied": 1, "function.requested quote": len(successful)},
                   "Release, replay, or admitted invocation audit count diverged")
            with closing(Api(base)) as health:
                verify(process.poll() is None and health.call("GET", "/healthz") == {"status": "ok"},
                       "A replica failed its final health check")

        # Check provenance after overlap, behavioral, replay, and durability checks for a useful baseline diagnostic.
        wrong = [x for x in successful if x["definition_version_header"] != str(x["expected_version"])]
        verify(not wrong and busy_call[1] is None,
               f"Both old calls survived rollout and fresh calls changed behavior; {len(wrong)}/{len(successful)} "
               f"successes lacked the expected Nexus-Definition-Version; error header present={busy_call[1] is not None}")
        def ms(end, start):
            return round((end - start) * 1000, 3)

        return {"old_version": old_version, "new_version": new_version, "observations": successful,
                "signed_preflight_while_busy": busy, "retry_without_receipt": stale, "winning_release_replayed": True,
                "both_gated_at_ack": True, "fresh_A_completed_while_B_gated": True, "busy_call_version_header": busy_call[1],
                "gates_ready_ms": ms(both_ready, gates_started), "signed_apply_ms": ms(acknowledged, submitted),
                "both_ready_to_ack_ms": ms(acknowledged, both_ready), "ack_to_fresh_A_ms": ms(newest, acknowledged),
                "existing_rows_verified": 1, "healthy_replicas": 2, "audit_delta": delta}


def run(core, worker, signer):
    started = datetime.now(timezone.utc).isoformat()
    with TemporaryDirectory(prefix="nexus-rollout-", dir="/tmp") as tmp:
        directory = Path(tmp)
        shim = worker_shim(directory, worker)
        private, public = directory / "release.key", directory / "release.pub"
        subprocess.run([signer, "keygen", "-private", private, "-public", public], check=True, timeout=10,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with private_database_core(core, worker_binary=str(shim), release_public_key=public) as fixture:
            peer, peer_process = fixture.start_replica()
            report = exercise(fixture, peer, peer_process, directory, signer, private)
            report["started_utc"] = started
            report["binary_sha256"] = {name: hashlib.sha256(Path(binary).read_bytes()).hexdigest()
                                       for name, binary in (("core", core), ("worker", worker), ("signer", signer))}
            report["traffic"] = run_traffic(fixture, peer, signer, private, directory)
            return fixture.serialize_report(report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--worker", type=executable, required=True)
    parser.add_argument("--signer", type=executable, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args.core, args.worker, args.signer)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
