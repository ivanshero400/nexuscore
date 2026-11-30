#!/usr/bin/env python3
"""Check Linux worker lifetime when its private issuing core dies during an admitted HTTP invocation."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, ExitStack
import ctypes
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import tempfile
import time

from local_client import Api, Project, local_address
from release_recovery import audit
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_worker_recovery import call, double, exited, outcome, owned_worker, wasm_fixtures


@contextmanager
def subreaper():
    """Make this runner the adopter of the issuing core's orphan, preserving the previous setting."""
    if not (hasattr(os, "P_PIDFD") and hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")
            and Path("/proc/self/task").is_dir()):
        raise RuntimeError("Requires Linux procfs, pidfd signaling and waitid(P_PIDFD)")
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
    prctl.restype = ctypes.c_int

    def option(command, value):
        if prctl(command, value, 0, 0, 0):
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))

    previous = ctypes.c_int()
    option(37, ctypes.addressof(previous))  # PR_GET_CHILD_SUBREAPER
    option(36, 1)  # PR_SET_CHILD_SUBREAPER
    try:
        yield
    finally:
        option(36, previous.value)


def milliseconds(end, start):
    return round(1000 * (end - start), 3)


@contextmanager
def verified_issuer(issuer, core):
    proc = Path(f"/proc/{issuer.pid}")
    fd = os.pidfd_open(issuer.pid)
    try:
        verify(issuer.poll() is None and (proc / "exe").samefile(core) and
               int((proc / "stat").read_text().rsplit(")", 1)[1].split()[1]) == os.getpid(),
               "Issuer identity did not match the fixture's own direct core process")
        yield fd
    finally:
        os.close(fd)


def stop_during_call(base, issuer, how, core, worker, pool, peer_calls, scoped, slow):
    with verified_issuer(issuer, core) as core_fd:
        dispatched = time.monotonic()
        active = pool.submit(call, base, slow, scoped, [])
        with owned_worker(issuer, worker, active) as (pid, child_fd, age):
            peer_success = peer_calls()
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            cpu_ticks = int(fields[11]) + int(fields[12])
            verify(cpu_ticks > 0 and int(fields[1]) == issuer.pid and not exited(child_fd) and not active.done(),
                   "Peer requests did not finish while the issuer's admitted worker was live")
            sent = time.monotonic()
            verify(sent - dispatched < 0.50, "Insufficient time left to distinguish process loss from a natural timeout")
            observed = False
            try:
                signal.pidfd_send_signal(core_fd, how)
                verify(exited(core_fd, 4500), "Private issuer did not stop within the fixture bound")
                core_exit = time.monotonic()
                core_status = issuer.wait(timeout=1)
                # Probe HTTP immediately in another thread. Waiting for a baseline orphan to time
                # out must not get added to either peer's service recovery measurement.
                recovery = pool.submit(peer_calls, sent, core_exit)
                verify(exited(child_fd, 3000), "Worker continued beyond its execution budget after issuer exit")
                child_exit = time.monotonic()
                try:
                    event = os.waitid(os.P_PIDFD, child_fd, os.WEXITED)
                except ChildProcessError:
                    event = None  # The draining issuer already reaped its worker.
                observed = True
                verify(event is None or event.si_pid == pid, "Subreaper observed a different child")
            finally:
                # Only an already-orphaned, identity-pinned child can reach this cleanup. It cannot
                # count as an observed result and never signals another process or sweeps children.
                if not observed and exited(core_fd, 1000):
                    if not exited(child_fd, 3000):
                        signal.pidfd_send_signal(child_fd, signal.SIGKILL)
                    if exited(child_fd, 2000):
                        try:
                            os.waitid(os.P_PIDFD, child_fd, os.WEXITED)
                        except ChildProcessError:
                            pass

            verify(not Path(f"/proc/{pid}").exists(), "Exact worker was not reaped")
            response, transport = None, None
            try:
                response = outcome(active.result(timeout=2))
            except (http.client.RemoteDisconnected, ConnectionResetError, ConnectionAbortedError) as exc:
                transport = type(exc).__name__
            recovered = recovery.result(timeout=4)
            exit_signal = None
            if event and event.si_code in (os.CLD_KILLED, os.CLD_DUMPED):
                exit_signal = signal.Signals(event.si_status).name
            return {
                "core_signal": how.name, "core_signal_via": "verified direct-child pidfd", "core_exit_status": core_status,
                "worker_cpu_ticks_before_signal": cpu_ticks, "clock_ticks_per_second": os.sysconf("SC_CLK_TCK"),
                "worker_age_at_observation_ms": round(1000 * age, 3), "worker_reaped_by_runner": event is not None,
                "worker_waitid_code": event.si_code if event else None, "worker_waitid_status": event.si_status if event else None,
                "worker_signal": exit_signal, "worker_exit_code": event.si_status if event and event.si_code == os.CLD_EXITED else None,
                "peer_calls_after_confirmed_issuer_exit": recovered,
                "signal_to_same_project_http_success_ms": recovered[0]["signal_to_completion_ms"],
                "signal_to_both_projects_http_success_ms": recovered[1]["signal_to_completion_ms"],
                "observed_core_exit_to_both_projects_http_success_ms": recovered[1]["observed_core_exit_to_completion_ms"],
                "worker_exit_timing": "Upper bound from pidfd observation after the issuing core exited",
                "dispatch_to_signal_ms": milliseconds(sent, dispatched),
                "signal_to_observed_core_exit_ms": milliseconds(core_exit, sent),
                "signal_to_observed_worker_exit_ms": milliseconds(child_exit, sent),
                "observed_core_exit_to_observed_worker_exit_ms": milliseconds(child_exit, core_exit),
                "dispatch_to_observed_worker_exit_ms": milliseconds(child_exit, dispatched),
                "remaining_original_worker_budget_ms": milliseconds(dispatched + 1, child_exit),
                "client_transport_exception": transport, "client_response": response, "survivor_completed_while_original_worker_live": peer_success,
            }


def drain_success(base, issuer, core, path, token):
    address = local_address(base)
    body = b'{"args":["21"]}'
    with verified_issuer(issuer, core) as fd, closing(http.client.HTTPConnection(*address, timeout=3)) as connection:
        connection.putrequest("POST", path)
        for name, value in (("Authorization", "Bearer " + token), ("Content-Type", "application/json"),
                            ("Content-Length", str(len(body))), ("Expect", "100-continue")):
            connection.putheader(name, value)
        connection.endheaders()
        with connection.sock.makefile("rb", buffering=0) as stream:
            verify(stream.readline(128) == b"HTTP/1.1 100 Continue\r\n" and stream.readline(4) == b"\r\n",
                   "Authorized request did not reach its body read before shutdown")
        sent = time.monotonic()
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        while time.monotonic() - sent < 2:
            try:
                with socket.create_connection(address, timeout=0.25):
                    pass
            except ConnectionRefusedError:
                break
            time.sleep(0.005)
        else:
            raise AssertionError("Private issuer continued accepting new connections")
        refused = time.monotonic()
        status, version, correct, transport = None, None, False, None
        try:
            connection.send(body)
            with connection.getresponse() as response:
                status = response.status
                version = response.getheader("Nexus-Definition-Version")
                correct = json.loads(response.read()) == {"result": "42"}
        except (http.client.RemoteDisconnected, http.client.IncompleteRead, ConnectionResetError,
                ConnectionAbortedError, BrokenPipeError) as exc:
            transport = type(exc).__name__
        finished = time.monotonic()
        return {"confirmed_interim_http": 100, "new_connection_refused_before_body": True,
                "signal_to_listener_refusal_ms": milliseconds(refused, sent),
                "body_send_to_client_outcome_ms": milliseconds(finished, refused),
                "http": status, "definition_version_header": version, "matched_result_42": correct,
                "transport_exception": transport, "core_exit_status": issuer.wait(timeout=4)}


def run(core, worker):
    started = datetime.now(timezone.utc).isoformat()
    modules = wasm_fixtures()
    with tempfile.TemporaryDirectory(prefix="nexus-parent-loss-") as tmp:
        binary = Path(tmp).resolve() / "nexus-worker"
        shutil.copyfile(worker, binary)
        binary.chmod(0o700)
        with private_database_core(core, worker_binary=str(binary)) as fixture, ExitStack() as clients:
            peer, survivor = fixture.start_replica()
            projects, editors, keys, states, rows = [], [], [], [], []
            for label, functions in (("issuer-loss", modules), ("issuer-neighbour", {"double": modules["double"]})):
                p = Project(fixture.base, fixture.admin, label)
                clients.callback(p.editor.close)
                clients.callback(p.deploy.close)
                p.provision({"resources": [{"name": "marks", "fields": [{"name": "label", "type": "text"}]}],
                             "functions": functions})
                rows.append(p.editor.call("POST", p.data("marks"), {"label": label}))
                states.append(p.editor.call("POST", p.path + "/freeze", {}))
                keys.append(clients.enter_context(closing(p.issue("function:double"))).token)
                projects.append(p)
                editors.append(clients.enter_context(closing(Api(peer, p.editor.token))))
            verify(all(state["mode"] == "production" for state in states), "Expected two frozen tenants")
            a, b = projects
            slow = a.path + "/functions/deadline"
            scoped = clients.enter_context(closing(a.issue("function:deadline"))).token
            initial = [audit(editor, p) for editor, p in zip(editors, projects)]

            def peer_calls(sent=None, core_exit=None):
                results = []
                for p, key, value in zip(projects, keys, (21, -7)):
                    result = double(peer, p.path + "/functions/double", key, value)
                    completed = time.monotonic()
                    if sent is not None:
                        result["signal_to_completion_ms"] = milliseconds(completed, sent)
                        result["observed_core_exit_to_completion_ms"] = milliseconds(completed, core_exit)
                    results.append(result)
                return results

            # An unchanged sibling runs the same long module to its real connected deadline.
            control = outcome(call(peer, slow, scoped, []))
            verify((control["http"], control["code"]) == (422, "function_timeout"), "Connected control did not time out")
            with subreaper(), ThreadPoolExecutor(max_workers=2) as pool:
                crash = stop_during_call(fixture.base, fixture.process, signal.SIGKILL, core, binary, pool,
                                         peer_calls, scoped, slow)
                graceful_base, graceful_process = fixture.start_replica()
                graceful = stop_during_call(graceful_base, graceful_process, signal.SIGTERM, core, binary, pool,
                                            peer_calls, scoped, slow)
            short_base, short_process = fixture.start_replica()
            short = drain_success(short_base, short_process, core, a.path + "/functions/double", keys[0])
            foreign = outcome(call(peer, b.path + "/functions/double", keys[0], [1]))
            verify((foreign["http"], foreign["code"]) == (403, "forbidden"), "Foreign scoped key crossed tenant boundary")
            deltas = []
            for editor, project, state, row, before in zip(editors, projects, states, rows, initial):
                verify(editor.call("GET", project.path + "/schema") == state and
                       editor.call("GET", project.data("marks")) == [row], "Fault changed frozen schema or original row")
                current = audit(editor, project)
                deltas.append({name: current["function.requested " + name] - before["function.requested " + name]
                               for name in ("deadline", "double")})
            expected_doubles_a = 4 + int(short["http"] == 200)
            verify(deltas == [{"deadline": 3, "double": expected_doubles_a}, {"deadline": 0, "double": 4}],
                   f"Unexpected admitted-call audit deltas {deltas}")
            with closing(Api(peer)) as public:
                verify(survivor.poll() is None and public.call("GET", "/healthz") == {"status": "ok"},
                       "Surviving replica failed its final health check")
            drained = graceful["client_response"] or {}
            crash_ok = (crash["core_exit_status"] == -signal.SIGKILL and crash["client_transport_exception"]
                        and crash["worker_signal"] == "SIGKILL" and crash["worker_reaped_by_runner"]
                        and crash["remaining_original_worker_budget_ms"] > 0 and crash["signal_to_observed_worker_exit_ms"] < 500)
            graceful_ok = (graceful["core_exit_status"] == 0 and not graceful["worker_reaped_by_runner"]
                           and drained.get("http") == 422 and drained.get("code") == "function_timeout")
            short_ok = (short["http"] == 200 and short["matched_result_42"] and short["core_exit_status"] == 0 and
                        short["definition_version_header"] == str(states[0]["version"]))
            verify(crash_ok and graceful_ok and short_ok,
                   f"Issuer SIGKILL: worker signal={crash['worker_signal']}, code={crash['worker_exit_code']}, "
                   f"{crash['signal_to_observed_worker_exit_ms']} ms from signal, budget margin "
                   f"{crash['remaining_original_worker_budget_ms']} ms, client={crash['client_transport_exception']}. "
                   f"SIGTERM: core exit={graceful['core_exit_status']}, client HTTP={drained.get('http')} {drained.get('code')}, "
                   f"transport={graceful['client_transport_exception']}, adopted={graceful['worker_reaped_by_runner']}. "
                   f"Drained double after listener refused: HTTP={short['http']} result_42={short['matched_result_42']} "
                   f"version={short['definition_version_header']} exit={short['core_exit_status']} transport={short['transport_exception']}. "
                   f"Connected control {control['elapsed_ms']} ms; peer A/B HTTP 200 after crash signal in "
                   f"{crash['signal_to_same_project_http_success_ms']}/{crash['signal_to_both_projects_http_success_ms']} ms, "
                   "schemas/rows/audit verified.")
            return fixture.serialize_report({"started_utc": started, "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
                "worker_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(), "module_sha256": modules["deadline"]["sha256"],
                "worker_deadline_ms": 1000, "connected_peer_deadline_control": control, "issuer_loss": crash, "graceful_shutdown": graceful,
                "graceful_success_after_listener_closed": short, "foreign_scoped_http": foreign["http"],
                "admission_audit_deltas_in_tenant_order": deltas, "unchanged_rows_and_schemas": 2, "peer_health": "ok"})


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
