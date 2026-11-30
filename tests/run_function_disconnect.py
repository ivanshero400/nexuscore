#!/usr/bin/env python3
"""Verify that a client's HTTP disconnect releases its isolated function worker before the deadline."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import hashlib
import http.client
import os
from pathlib import Path
import shutil
import signal
import socket
import tempfile
import time

from local_client import Api, Project, local_address
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_worker_recovery import call, double, exited, outcome, owned_worker, wasm_fixtures


# The HTTP function handler gives each worker invocation one second.
DEADLINE_SECONDS = 1.0


def await_status(connection):
    """Return the HTTP status if the client received response headers."""
    try:
        response = connection.getresponse()
    except (http.client.RemoteDisconnected, ConnectionResetError, ConnectionAbortedError):
        return None
    with closing(response):
        return response.status


def recovered_double(base, path, token, units):
    """Account for a worker that has exited but whose handler is still releasing its slot."""
    start = time.monotonic()
    busy = 0
    while True:
        status, body, _ = call(base, path, token, [units])
        if status == 200 and body == {"result": str(2 * units)}:
            return {"http": status, "busy_retries": busy, "elapsed_ms": round(1000 * (time.monotonic() - start), 3)}
        if status != 429 or body.get("error", {}).get("code") != "worker_busy" or busy >= 5:
            raise AssertionError(f"Fresh invocation did not return the expected result (HTTP {status})")
        busy += 1
        time.sleep(0.01)


def disconnect(fixture, binary, pool, slow, scoped, fast, keys, number):
    headers = {"Authorization": "Bearer " + scoped, "Content-Type": "application/json"}
    with closing(http.client.HTTPConnection(*local_address(fixture.base), timeout=4)) as connection:
        connection.connect()
        transport = connection.sock
        dispatched = time.monotonic()
        connection.request("POST", slow, body=b'{"args":[]}', headers=headers)
        active = pool.submit(await_status, connection)
        with owned_worker(fixture.process, binary, active) as (pid, fd, observed_age):
            # A second ordinary request sees the original operation holding this tenant's slot.
            slot = outcome(call(fixture.base, fast[0], keys[0], [number]))
            verify((slot["http"], slot["code"]) == (429, "worker_busy"),
                   "The monitored invocation did not hold its project worker slot")
            during = double(fixture.base, fast[1], keys[1], number + 10)
            verify(not exited(fd) and not active.done(), "Neighbour did not finish while the original worker was live")
            detached = time.monotonic()
            verify(detached - dispatched < DEADLINE_SECONDS and not active.done() and not exited(fd),
                   "The client must disconnect while its own worker is still alive")
            # Both request body and headers are complete. Close only this client's socket;
            # the API and the worker receive no signal from the test.
            transport.shutdown(socket.SHUT_RDWR)
            connection.close()
            cutoff = dispatched + DEADLINE_SECONDS
            remaining_ms = max(0, int((cutoff - time.monotonic()) * 1000))
            if not exited(fd, remaining_ms):
                raise AssertionError("Direct worker remained alive until the original one-second HTTP budget elapsed")
            process_path = Path(f"/proc/{pid}")
            while process_path.exists() and time.monotonic() < cutoff:
                time.sleep(0.001)
            reaped = time.monotonic()
            verify(not process_path.exists() and reaped < cutoff,
                   "Worker exit and reaping were not confirmed before the original deadline")
        client_status = active.result(timeout=3)
        verify(client_status is None, "The function client received an HTTP reply before disconnecting")

    first = recovered_double(fixture.base, fast[0], keys[0], number)
    recovered_at = time.monotonic()
    verify(recovered_at < cutoff, "Fresh same-project HTTP call did not complete before the original deadline")
    second = double(fixture.base, fast[1], keys[1], -number)
    return {"child_identity_verified": True, "child_age_when_observed_ms": round(observed_age * 1000, 3),
            "same_project_while_running": slot, "client_received_http_response": False,
            "dispatch_to_disconnect_ms": round(1000 * (detached - dispatched), 3),
            "disconnect_to_reap_ms": round(1000 * (reaped - detached), 3),
            "dispatch_to_reap_ms": round(1000 * (reaped - dispatched), 3),
            "reaped_before_deadline_by_ms": round(1000 * (cutoff - reaped), 3),
            "other_project_while_original_worker_live": during,
            "disconnect_to_same_project_http_success_ms": round(1000 * (recovered_at - detached), 3),
            "dispatch_to_same_project_http_success_ms": round(1000 * (recovered_at - dispatched), 3),
            "same_project_http_success_before_deadline_by_ms": round(1000 * (cutoff - recovered_at), 3),
            "pidfd_exited_and_proc_entry_gone": True, "same_project_after_disconnect": first,
            "other_project_after_disconnect": second}


def run(core, worker):
    if not hasattr(os, "pidfd_open") or not Path("/proc/self/task").is_dir():
        raise RuntimeError("This fixture requires Linux procfs and pidfds")
    started = datetime.now(timezone.utc).isoformat()
    modules = wasm_fixtures()
    with tempfile.TemporaryDirectory(prefix="nexus-function-client-") as directory:
        binary = Path(directory).resolve() / "nexus-worker"
        shutil.copyfile(worker, binary)
        binary.chmod(0o700)
        with private_database_core(core, worker_binary=str(binary)) as fixture, ExitStack() as clients:
            projects, keys, states, rows = [], [], [], []
            for label, functions in (("client-disconnect", modules), ("neighbour", {"double": modules["double"]})):
                project = Project(fixture.base, fixture.admin, label)
                projects.append(project)
                for client in (project.editor, project.deploy):
                    clients.callback(client.close)
                project.provision({"resources": [{"name": "marks", "fields": [{"name": "label", "type": "text", "required": True}]}],
                                   "functions": functions})
                rows.append(project.editor.call("POST", project.data("marks"), {"label": label}))
                keys.append(clients.enter_context(closing(project.issue("function:double"))).token)
                states.append(project.editor.call("POST", project.path + "/freeze", {}))
            verify(all(state["mode"] == "production" for state in states), "Expected frozen project definitions")
            owner = projects[0]
            scoped = clients.enter_context(closing(owner.issue("function:deadline"))).token
            fast = [project.path + "/functions/double" for project in projects]
            slow = owner.path + "/functions/deadline"
            def counters(name="function_cancellations_since_start"):
                return [p.editor.call("GET", p.path + "/metrics").get(name, 0)
                        for p in projects]

            def admitted():
                events = [[entry["event"] for entry in p.editor.call("GET", p.path + "/audit")] for p in projects]
                return [[project_events.count("function.requested " + name) for name in ("deadline", "double")]
                        for project_events in events]

            initial_counters, initial_audit = counters(), admitted()
            initial_errors = counters("errors_since_start")
            before = [double(fixture.base, path, key, 5) for path, key in zip(fast, keys)]
            natural = outcome(call(fixture.base, slow, scoped, []))
            verify((natural["http"], natural["code"]) == (422, "function_timeout"),
                   "The identical invocation over an open connection did not reach its ordinary deadline")
            after_deadline = counters()
            verify(after_deadline == initial_counters, "The server counted a connected deadline as a client cancellation")
            with ThreadPoolExecutor(max_workers=1) as pool:
                trials, observed = [], []
                for i in range(1, 4):
                    trials.append(disconnect(fixture, binary, pool, slow, scoped, fast, keys, i))
                    observed.append([n - initial for n, initial in zip(counters(), initial_counters)])
            for project, state, row in zip(projects, states, rows):
                verify(project.editor.call("GET", project.path + "/schema") == state, "Project definition changed")
                verify(project.editor.call("GET", project.data("marks")) == [row], "Project records changed")
            audit_delta = [[n - initial for n, initial in zip(after, before)]
                          for after, before in zip(admitted(), initial_audit)]
            verify(audit_delta == [[4, 4], [0, 7]], "Function admission audit disagrees with the actual workload")
            with closing(Api(fixture.base)) as client:
                verify(client.call("GET", "/healthz") == {"status": "ok"} and fixture.process.poll() is None,
                       "Core failed final readiness")
            verify(observed == [[1, 0], [2, 0], [3, 0]],
                   f"Three workers were reaped before their deadlines; function cancellation metric deltas (A,B): "
                   f"{observed}, expected [[1, 0], [2, 0], [3, 0]]")
            errors = [n - initial for n, initial in zip(counters("errors_since_start"), initial_errors)]
            # One natural timeout, one in-flight worker_busy and one cancellation per trial,
            # plus any further busy replies before the same-project follow-up succeeds.
            expected_errors = 1 + 2 * len(trials) + sum(t["same_project_after_disconnect"]["busy_retries"] for t in trials)
            verify(errors == [expected_errors, 0], f"Unexpected handler error deltas: {errors}, expected {[expected_errors, 0]}")
            return fixture.serialize_report({
                "started_utc": started, "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
                "worker_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(), "module_sha256": modules["deadline"]["sha256"],
                "frozen_projects": 2, "configured_worker_deadline_ms": int(1000 * DEADLINE_SECONDS),
                "timer_origin": "Before the complete authorized HTTP request was sent on an established connection",
                "initial_double_invocations": before, "connected_deadline_control": natural,
                "client_disconnect_trials": trials, "confirmed_reaped_before_deadline": len(trials),
                "function_cancellations_since_start": {"tenant_order": ["a", "b"], "initial": initial_counters,
                    "after_connected_timeout": after_deadline, "deltas_after_each_disconnect": observed,
                    "final_delta": {"a": observed[-1][0], "b": observed[-1][1]}},
                "handler_error_deltas": {"a": errors[0], "b": errors[1]},
                "admission_audit_deltas": {"a": {"deadline": audit_delta[0][0], "double": audit_delta[0][1]},
                                           "b": {"deadline": audit_delta[1][0], "double": audit_delta[1][1]}},
                "unchanged_project_records_and_schemas": 2, "core_health": "ok",
            })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--worker", required=True, type=executable)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args.core, args.worker)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
