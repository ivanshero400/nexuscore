#!/usr/bin/env python3
"""Exercise versioned formula definitions, worker errors and scoped concurrent invocations."""

import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import signal
import threading
import time

from load import percentiles
from local_client import Api, Project
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core


RESOURCE = {"name": "orders", "fields": [
    {"name": "status", "type": "text", "required": True},
    {"name": "units", "type": "integer", "required": True},
]}
FINAL_FORMULA = "require(arg0 > 0, arg0 * 125 + 50)"
B_FORMULA = "arg0 + 7"
SAFE_CODES = {"invalid_input", "invalid_function", "function_limit", "function_capability_denied",
              "function_arithmetic", "function_precondition", "function_conflict", "function_failed", "worker_busy", "worker_disabled",
              "production_frozen", "forbidden", "workflow_conflict", "function_timeout"}


def checked(api, method, path, body, *, phase, status=200, code=None):
    actual, raw = api.raw(method, path, body)
    value = json.loads(raw)
    detail = value.get("error")
    observed = detail.get("code") if isinstance(detail, dict) else None
    if (actual, observed) != (status, code):
        safe = observed if observed in SAFE_CODES else None
        raise AssertionError(f"{phase}: received HTTP {actual} {safe or ''}; expected HTTP {status} {code or ''}")
    if code and not detail.get("message"):
        raise AssertionError(f"{phase}: missing machine error explanation")
    return actual, value


def formula(expression):
    return {"arity": 1, "expression": expression}


def invoke(client, path, number):
    return client.raw("POST", path, {"args": [str(number)]})


def calculation(tenant, number):
    return number * 125 + 50 if tenant == 0 else number + 7


def load_bursts(base, paths, keys, bursts):
    per_burst = 8
    started = time.monotonic()

    def one(gate, task):
        tenant = task % 2
        value = task + 1
        with closing(Api(base, keys[tenant].token)) as client:
            gate.wait(timeout=5)
            start = time.monotonic()
            status, content = invoke(client, paths[tenant], value)
            elapsed = time.monotonic() - start
        body = json.loads(content)
        if status == 200 and body == {"result": str(calculation(tenant, value))}:
            return tenant, status, elapsed
        if status == 429 and body.get("error", {}).get("code") == "worker_busy":
            return tenant, status, elapsed
        raise AssertionError(f"Unexpected concurrent function result or worker error (HTTP {status})")

    samples = []
    with ThreadPoolExecutor(max_workers=per_burst) as pool:
        for burst in range(bursts):
            gate = threading.Barrier(per_burst)
            futures = [pool.submit(one, gate, burst * per_burst + i) for i in range(per_burst)]
            samples.extend(f.result(timeout=12) for f in futures)
    duration = time.monotonic() - started
    by_tenant = {}
    for tenant in range(2):
        observed = [(status, elapsed) for owner, status, elapsed in samples if owner == tenant]
        counts = Counter(status for status, _ in observed)
        verify(len(observed) == bursts * per_burst // 2 and counts[200] > 0, "Tenant failed to obtain a successful execution")
        by_tenant[("a", "b")[tenant]] = {
            "attempted": len(observed), "status_counts": dict(sorted(counts.items())),
            "http_latency_ms": percentiles([elapsed for _, elapsed in observed]),
            "successful_http_latency_ms": percentiles([elapsed for status, elapsed in observed if status == 200]),
            "worker_busy_http_latency_ms": percentiles([elapsed for status, elapsed in observed if status == 429]),
        }
    return {"synchronized_bursts": bursts, "requests_per_burst": per_burst, "total_requests": len(samples),
            "elapsed_seconds": round(duration, 3), "completed_http_per_second": round(len(samples) / duration, 2),
            "tenants": by_tenant, "status_counts": dict(sorted(Counter(s for _, s, _ in samples).items()))}


def run(core, worker, bursts):
    if not 1 <= bursts <= 256:
        raise ValueError("Specify 1 to 256 bursts")
    started = datetime.now(timezone.utc).isoformat()
    with private_database_core(core, worker_binary=worker) as fixture, ExitStack() as clients:
        projects, specs, states, keys, original = [], [], [], [], []
        for tenant, expression in enumerate(("arg0 + 1", B_FORMULA)):
            project = Project(fixture.base, fixture.admin, ("formula-a", "formula-b")[tenant])
            projects.append(project)
            for client in (project.editor, project.deploy):
                clients.callback(client.close)
            spec = {"resources": [deepcopy(RESOURCE)], "functions": {
                "quote": formula(expression), "identity": formula("arg0")}}
            proposal = {"base_version": 0, "spec": spec}
            checked(project.editor, "POST", project.path + "/schema/plan", proposal, phase="draft formula plan")
            checked(project.editor, "POST", project.path + "/schema", proposal, phase="draft formula apply")
            specs.append(spec)
            states.append(project.editor.call("GET", project.path + "/schema"))
            key = project.issue("function:quote")
            clients.callback(key.close)
            keys.append(key)
            original.append(project.editor.call("POST", project.data("orders"),
                                                {"status": ("open", "placed")[tenant], "units": 3 + tenant}))
        a, b = projects
        paths = [p.path + "/functions/quote" for p in projects]
        for i, expected in enumerate((3, 9)):
            out = keys[i].call("POST", paths[i], {"args": ["2"]})
            verify(out == {"result": str(expected)}, "Draft formula produced the wrong tenant result")

        # Change only the expression so plan and digest handling are exercised
        # independently of data resources, permissions and function names.
        revised = deepcopy(specs[0])
        revised["functions"]["quote"] = formula(FINAL_FORMULA)
        change = {"base_version": states[0]["version"], "spec": revised}
        _, plan = checked(a.editor, "POST", a.path + "/schema/plan", change, phase="expression-only revision")
        verify("update function definitions" in plan["changes"] and plan["digest"] != states[0]["digest"],
               "Compiler omitted the expression-only change")
        updated = a.editor.call("POST", a.path + "/schema", change)
        verify(updated["version"] == states[0]["version"] + 1 and updated["digest"] == plan["digest"],
               "Applying the revised formula did not install the planned version")
        unchanged = a.editor.call("GET", a.path + "/schema")
        history = a.editor.call("GET", a.path + "/versions")

        def rejected_plan(target, name, code):
            actual, body = checked(a.editor, "POST", a.path + "/schema/plan",
                                   {"base_version": updated["version"], "spec": target},
                                   phase=name, status=400, code=code)
            return {"http": actual, "code": body["error"]["code"]}

        invalid = {}
        for name, expression, code in (("capability", "send(arg0)", "function_capability_denied"),
                                       ("source_length", "arg0" + " + 1" * 300, "function_limit")):
            target = deepcopy(revised)
            target["functions"]["quote"] = formula(expression)
            invalid[name] = rejected_plan(target, name, code)
        mixed = deepcopy(revised)
        # The independently valid i64 doubling module from the worker guide.
        module = "AGFzbQEAAAABBgFgAX4BfgMCAQAHBwEDcnVuAAAKCQEHACAAQgJ+Cw=="
        mixed["functions"]["quote"].update(module=module, sha256=hashlib.sha256(base64.b64decode(module)).hexdigest())
        invalid["expression_and_module"] = rejected_plan(mixed, "two function implementations", "function_conflict")
        conflict = deepcopy(revised)
        conflict["workflows"] = {"close": {"inputs": {"order": "uuid"}, "steps": [
            {"name": "mark", "op": "update", "resource": "orders", "id": "$in.order", "set": {"status": "paid"}},
            {"name": "finish", "op": "update", "resource": "orders", "id": "$in.order", "when": {"status": "open"},
             "set": {"status": "closed"}}]}}
        invalid["workflow"] = rejected_plan(conflict, "contradictory workflow", "workflow_conflict")
        verify(a.editor.call("GET", a.path + "/schema") == unchanged and a.editor.call("GET", a.path + "/versions") == history,
               "Rejected plans changed installed definitions or version history")

        reader = clients.enter_context(closing(a.issue("reader")))
        verify("functions" not in reader.call("GET", a.path + "/schema")["spec"], "Reader received private formulas")
        frozen = [p.editor.call("POST", p.path + "/freeze", {}) for p in projects]
        verify(all(s["mode"] == "production" for s in frozen), "Both projects must be frozen")
        blocked, _ = checked(a.editor, "POST", a.path + "/schema", {"spec": specs[0], "base_version": updated["version"]},
                             phase="frozen schema edit", status=409, code="production_frozen")

        denied = {}
        for label, client, path in (("read_role", reader, paths[0]),
                                    ("wrong_function", keys[0], a.path + "/functions/identity"),
                                    ("credential_a_in_b", keys[0], paths[1]), ("credential_b_in_a", keys[1], paths[0])):
            denied[label], _ = checked(client, "POST", path, {"args": ["2"]}, phase=label,
                                       status=403, code="forbidden")
        precondition, rejected = checked(keys[0], "POST", paths[0], {"args": ["0"]},
                                         phase="zero quantity", status=422, code="function_precondition")
        overflow, error = checked(keys[0], "POST", paths[0], {"args": ["9223372036854775807"]},
                                  phase="checked multiplication overflow", status=422, code="function_arithmetic")
        for i in range(2):
            verify(keys[i].call("POST", paths[i], {"args": ["2"]}) == {"result": str(calculation(i, 2))},
                   "Frozen formula returned wrong value after arithmetic rejection")
        load_report = load_bursts(fixture.base, paths, keys, bursts)
        for i, p in enumerate(projects):
            recovery_input = (3, -3)[i]
            verify(keys[i].call("POST", paths[i], {"args": [str(recovery_input)]}) == {"result": str(calculation(i, recovery_input))},
                   "Worker did not recover after bounded concurrent requests")
            verify(p.editor.call("GET", p.data("orders")) == [original[i]] and
                   p.editor.call("GET", p.path + "/schema") == frozen[i],
                   "Function execution changed records or the installed definition")
        with closing(Api(fixture.base)) as public:
            verify(fixture.process.poll() is None and public.call("GET", "/healthz") == {"status": "ok"},
                   "Core failed readiness after function workload")
        return fixture.serialize_report({
            "started_utc": started, "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
            "worker_sha256": hashlib.sha256(Path(worker).read_bytes()).hexdigest(),
            "projects": 2, "project_mode": "production", "draft_formula_revision": {
                "before": states[0]["version"], "after": updated["version"], "plan_identified_function_change": True},
            "rejected_plans": invalid, "signed_release_required_on_frozen_edit_http": blocked,
            "authorization_denials_http": denied, "overflow": {"http": overflow, "code": error["error"]["code"]},
            "precondition": {"http": precondition, "code": rejected["error"]["code"]},
            "bounded_concurrent_http": load_report, "successful_post_load_calls": 2, "unchanged_rows": len(original),
            "final_readiness": "ok",
        })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--worker", required=True, type=executable)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--bursts", type=int, default=4, help="1 to 256 synchronized eight-request bursts")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args.core, args.worker, args.bursts)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
