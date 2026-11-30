#!/usr/bin/env python3
"""Exercise native function worker launch failures, child interruption, and an ordinary deadline."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import select
import shutil
import signal
import tempfile
import time

from local_client import Api, Project
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core


def wasm_fixtures():
    fixtures = Path(__file__).resolve().parents[1] / "cmd/nexus-worker/testdata"
    functions = {}
    for name, arity in (("double", 1), ("infinite", 0)):
        wasm = bytes.fromhex((fixtures / (name + ".hex")).read_text(encoding="ascii"))
        functions["deadline" if name == "infinite" else name] = {
            "arity": arity, "module": base64.b64encode(wasm).decode(), "sha256": hashlib.sha256(wasm).hexdigest(),
        }
    return functions


def elapsed_ms(start):
    return round((time.monotonic() - start) * 1000, 3)


def call(base, path, key, args):
    with closing(Api(base, key)) as client:
        start = time.monotonic()
        status, raw = client.raw("POST", path, {"args": [str(a) for a in args]})
        elapsed = elapsed_ms(start)
    return status, json.loads(raw), elapsed


def outcome(response):
    status, body, elapsed = response
    code = body.get("error", {}).get("code")
    known = {"worker_unavailable", "function_failed", "function_timeout", "worker_busy", "worker_disabled", "forbidden"}
    return {"http": status, "code": code if code in known else None, "elapsed_ms": elapsed}


def double(base, path, key, value):
    status, body, elapsed = call(base, path, key, [value])
    verify(status == 200 and body == {"result": str(value * 2)}, f"Valid double invocation failed (HTTP {status})")
    return {"http": status, "elapsed_ms": elapsed}


def exited(pidfd, timeout_ms=0):
    poll = select.poll()
    poll.register(pidfd, select.POLLIN)
    return bool(poll.poll(timeout_ms))


def direct_children(parent):
    ids = set()
    # An exec.Cmd child can belong to any Go OS thread, not necessarily the main task.
    child_lists = list(Path(f"/proc/{parent.pid}/task").glob("*/children"))
    if not child_lists:
        # Linux kernels can omit per-thread children lists. Read only PPIDs to
        # find candidates; owned_worker verifies identity before any signal.
        for entry in Path("/proc").iterdir():
            if entry.name.isdecimal():
                try:
                    fields = (entry / "stat").read_text(errors="replace").rsplit(")", 1)[1].split()
                    if int(fields[1]) == parent.pid:
                        ids.add(int(entry.name))
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    continue
        return ids
    for children in child_lists:
        try:
            ids.update(int(pid) for pid in children.read_text().split())
        except (FileNotFoundError, ProcessLookupError):
            continue
    return ids


@contextmanager
def owned_worker(parent, binary, request):
    """Yield a pidfd only for a running direct child executing this fixture's immutable worker copy."""
    until = time.monotonic() + 3
    child = None
    while child is None and time.monotonic() < until and not request.done() and parent.poll() is None:
        for pid in direct_children(parent):
            fd = None
            matched = False
            try:
                # Open the pidfd before resolving /proc. The signal below cannot target a recycled PID.
                fd = os.pidfd_open(pid)
                proc = Path(f"/proc/{pid}")
                stat = (proc / "stat").read_text().rsplit(")", 1)[1].split()
                argv = (proc / "cmdline").read_bytes().rstrip(b"\x00").split(b"\x00")
                matched = (int(stat[1]) == parent.pid and os.readlink(proc / "exe") == str(binary) and
                           (proc / "exe").samefile(binary) and argv == [os.fsencode(binary), b"__isolated_worker"] and
                           int(stat[11]) + int(stat[12]) > 0 and not exited(fd))
                if matched:
                    age = time.clock_gettime(time.CLOCK_BOOTTIME) - int(stat[19]) / os.sysconf("SC_CLK_TCK")
                    child = (pid, fd, age)
                    break
            except (FileNotFoundError, ProcessLookupError):
                pass
            finally:
                if fd is not None and not matched:
                    os.close(fd)
        if child is None:
            time.sleep(0.002)
    if child is None:
        status = outcome(request.result(timeout=4)) if request.done() else {}
        raise AssertionError(f"Did not observe the fixture worker before completion (HTTP {status.get('http')}, {status.get('code')})")
    try:
        yield child
    finally:
        os.close(child[1])


def run(core, worker):
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal") or not Path("/proc/self/task").is_dir():
        raise RuntimeError("This process interruption fixture requires Linux procfs and pidfd signaling")
    started = datetime.now(timezone.utc).isoformat()
    modules = wasm_fixtures()
    with tempfile.TemporaryDirectory(prefix="nexus-worker-recovery-") as private:
        binary = Path(private).resolve() / "nexus-worker"
        parked = binary.with_suffix(".offline")
        shutil.copyfile(worker, binary)
        binary.chmod(0o700)
        worker_hash = hashlib.sha256(binary.read_bytes()).hexdigest()
        with private_database_core(core, worker_binary=str(binary)) as fixture, ExitStack() as clients:
            base = fixture.base
            projects, fast_keys, records, states = [], [], [], []
            for name, functions in (("worker-loss", modules), ("worker-neighbour", {"double": modules["double"]})):
                p = Project(base, fixture.admin, name)
                projects.append(p)
                for client in (p.editor, p.deploy):
                    clients.callback(client.close)
                p.provision({"resources": [{"name": "marks", "fields": [{"name": "label", "type": "text", "required": True}]}],
                             "functions": functions})
                records.append(p.editor.call("POST", p.data("marks"), {"label": name}))
                fast_keys.append(clients.enter_context(closing(p.issue("function:double"))).token)
                states.append(p.editor.call("POST", p.path + "/freeze", {}))
            verify(all(s["mode"] == "production" for s in states), "Expected frozen projects")
            a, b = projects
            long_key = clients.enter_context(closing(a.issue("function:deadline"))).token
            fast = [p.path + "/functions/double" for p in projects]
            slow = a.path + "/functions/deadline"
            def verify_projects():
                for index, project in enumerate(projects):
                    verify(project.editor.call("GET", project.data("marks")) == [records[index]] and
                           project.editor.call("GET", project.path + "/schema") == states[index],
                           "Project state changed across worker failures")

            before = [double(base, fast[i], fast_keys[i], i + 2) for i in range(2)]
            foreign = outcome(call(base, fast[1], fast_keys[0], [4]))
            verify((foreign["http"], foreign["code"]) == (403, "forbidden"), "Foreign function credential accepted")

            # Never rename the operator-supplied binary: only this fixture's private executable moves.
            binary.rename(parked)
            try:
                missing = outcome(call(base, fast[0], fast_keys[0], [5]))
                verify(not binary.exists(), "Missing-path probe did not target the absent fixture executable")
            finally:
                parked.rename(binary)
            after_restore = double(base, fast[0], fast_keys[0], 7)

            with ThreadPoolExecutor(max_workers=1) as pool:
                active = pool.submit(call, base, slow, long_key, [])
                with owned_worker(fixture.process, binary, active) as (pid, fd, age):
                    verify(age < 0.85 and not active.done(), "Private worker was too close to its ordinary deadline")
                    sent = time.monotonic()
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                    interrupted = outcome(active.result(timeout=4))
                    signal_to_http_ms = elapsed_ms(sent)
                    tracked_exited = exited(fd, 1000)
                    proc_gone = not Path(f"/proc/{pid}").exists()
                    verify(tracked_exited and proc_gone, "Interrupted direct child was not reaped after its HTTP response")
                after_signal = []
                for i in range(2):
                    after_signal.append(double(base, fast[i], fast_keys[i], 11+i))
                kill_to_recovered_ms = elapsed_ms(sent)
                verify_projects()
                # Collect both observations before checking error classification for the baseline run.
                if any((r["http"], r["code"]) != (503, "worker_unavailable") for r in (missing, interrupted)):
                    raise AssertionError(
                        f"Missing executable returned HTTP {missing['http']} {missing['code']}; "
                        f"interrupted worker returned HTTP {interrupted['http']} {interrupted['code']}. "
                        f"Expected HTTP 503 worker_unavailable in both cases; child reaped={proc_gone}, "
                        f"A/B retries HTTP {[r['http'] for r in after_signal]}, signal-to-recovered {kill_to_recovered_ms} ms, "
                        "both schemas and records unchanged")

                # Control: let the same module hit the core's natural deadline. A second
                # tenant must be able to run normally while A holds its sole worker slot.
                normal = pool.submit(call, base, slow, long_key, [])
                with owned_worker(fixture.process, binary, normal) as (_, fd, _):
                    busy = outcome(call(base, fast[0], fast_keys[0], [3]))
                    concurrent_b = double(base, fast[1], fast_keys[1], 6)
                    verify(not exited(fd) and not normal.done(), "Bystander invocation did not overlap the active A worker")
                    deadline = outcome(normal.result(timeout=4))
                    verify(exited(fd, 1000), "Deadline worker remained live")
            verify((busy["http"], busy["code"]) == (429, "worker_busy"), "Per-project worker slot was not enforced")
            verify((deadline["http"], deadline["code"]) == (422, "function_timeout"),
                   f"Natural deadline returned HTTP {deadline['http']} {deadline['code']}")
            final_calls = [double(base, fast[i], fast_keys[i], -3-i) for i in range(2)]
            verify_projects()
            with closing(Api(base)) as public:
                verify(public.call("GET", "/healthz") == {"status": "ok"} and fixture.process.poll() is None,
                       "Core failed readiness after worker recovery")
            return fixture.serialize_report({
                "started_utc": started, "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
                "private_worker_copy_sha256": worker_hash, "deadline_module_sha256": modules["deadline"]["sha256"],
                "frozen_tenants": 2, "before_faults": before, "cross_tenant_http": foreign["http"],
                "missing_executable": missing, "success_after_path_restored": after_restore,
                "interrupted_worker": {**interrupted, "direct_child_and_executable_verified": True,
                    "signal": "SIGKILL", "signal_via": "pidfd", "observed_process_age_ms": round(age*1000, 3),
                    "signal_to_http_ms": signal_to_http_ms, "pidfd_exited": tracked_exited, "proc_entry_gone": proc_gone,
                    "signal_to_both_tenants_success_ms": kill_to_recovered_ms, "subsequent_a_b": after_signal},
                "natural_deadline": deadline, "same_tenant_peer_during_deadline": busy,
                "neighbour_while_a_worker_alive": concurrent_b, "after_all_faults": final_calls,
                "schemas_and_records_unchanged": 2, "core_health": "ok",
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
