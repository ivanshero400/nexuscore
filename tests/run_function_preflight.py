#!/usr/bin/env python3
"""Check WebAssembly ABI declarations before draft and signed production changes commit."""

import argparse
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory
import time

from local_client import Api, Project
from release_recovery import audit, release, sign
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_worker_recovery import wasm_fixtures


def post(client, path, body):
    status, raw = client.raw("POST", path, body)
    return status, json.loads(raw)


def mismatch(phase, reply):
    status, value = reply
    code = value.get("error", {}).get("code")
    if (status, code) != (400, "function_abi_mismatch"):
        known = {"function_abi_mismatch", "invalid_function", "invalid_release", "version_conflict"}
        raise AssertionError(f"{phase}: received HTTP {status} {code if code in known else ''}; "
                             "expected HTTP 400 function_abi_mismatch")
    return {"http": status, "code": code}


def upgrade_legacy_project(fixture, previous_core_sha256, doubler):
    legacy = Project(fixture.base, fixture.admin, "legacy-wasm-abi")
    with closing(legacy.editor), closing(legacy.deploy):
        legacy.provision({"resources": [{"name": "marks", "fields": [{"name": "title", "type": "text"}]}],
                          "functions": {"double": {**doubler, "arity": 2}}})
        row = legacy.editor.call("POST", legacy.data("marks"), {"title": "before upgrade"})
        path = legacy.path
        installed = legacy.editor.call("GET", path + "/schema")
        history = legacy.editor.call("GET", path + "/versions")
        verify(installed["mode"] == "development" and installed["spec"]["functions"]["double"]["arity"] == 2,
               "Previous core did not install the legacy declaration")
        # Only the previous binary has touched this project so far. The current
        # process attaches to the same database with the existing project keys.
        base, process = fixture.start_replica()
        with closing(Api(base, legacy.editor.token)) as editor:
            verify(editor.call("GET", path + "/schema") == installed, "Upgrade silently altered the legacy definition")
            refusal = mismatch("freeze legacy mismatched ABI", post(editor, path + "/freeze", {}))
            verify(editor.call("GET", path + "/schema") == installed and editor.call("GET", path + "/versions") == history,
                   "Rejected promotion changed the mode or version history")
            fixed = deepcopy(installed["spec"])
            fixed["functions"]["double"]["arity"] = 1
            request = {"base_version": installed["version"], "spec": fixed}
            plan = editor.call("POST", path + "/schema/plan", request)
            repaired = editor.call("POST", path + "/schema", request)
            verify(repaired["version"] == installed["version"] + 1 and repaired["digest"] == plan["digest"] and
                   repaired["spec"]["functions"]["double"] == doubler, "Repair did not preserve the existing module")
            promoted = editor.call("POST", path + "/freeze", {})
            verify(promoted["mode"] == "production" and promoted["version"] == repaired["version"] and
                   editor.call("GET", legacy.data("marks")) == [row], "Promotion changed the corrected project or row")
            key = editor.call("POST", path + "/keys", {"role": "function:double"})["key"]
            with closing(Api(base, key)) as scoped:
                result = scoped.call("POST", path + "/functions/double", {"args": ["21"]})
            verify(result == {"result": "42"} and process.poll() is None, "Corrected frozen function failed")
            return base, {"previous_core_sha256": previous_core_sha256,
                          "original_mode": installed["mode"], "original_version": installed["version"],
                          "freeze_rejection": refusal, "repaired_version": repaired["version"],
                          "promoted_mode": promoted["mode"], "module_unchanged": True,
                          "result_for_21": result["result"], "existing_rows_verified": 1}


def mixed_worker(core, previous_worker, doubler):
    with private_database_core(core, worker_binary=previous_worker) as fixture:
        wasm = Project(fixture.base, fixture.admin, "wasm-mixed-worker")
        expression = Project(fixture.base, fixture.admin, "expression-mixed-worker")
        with closing(wasm.editor), closing(wasm.deploy), closing(expression.editor), closing(expression.deploy):
            initial = wasm.editor.call("GET", wasm.path + "/schema")
            archive = wasm.editor.call("GET", wasm.path + "/export")
            history = wasm.editor.call("GET", wasm.path + "/versions")
            verify(initial["version"] == 0 and not archive["records"], "Mixed-worker project was not fresh")
            proposal = {"base_version": 0, "spec": {"resources": [], "functions": {"double": doubler}}}
            observations = {}
            for name, endpoint in (("plan", "/schema/plan"), ("apply", "/schema")):
                started = time.monotonic()
                status, reply = post(wasm.editor, wasm.path + endpoint, proposal)
                elapsed = round(1000 * (time.monotonic() - started), 3)
                code = reply.get("error", {}).get("code")
                safe = code if code in ("worker_unavailable", "worker_disabled", "function_abi_mismatch", "invalid_function") else None
                observations[name] = {"http": status, "code": safe, "elapsed_ms": elapsed}
            verify(all((v["http"], v["code"]) == (503, "worker_unavailable") for v in observations.values()),
                   f"Expected two HTTP 503 worker_unavailable responses from the older worker: {observations}")
            verify(wasm.editor.call("GET", wasm.path + "/schema") == initial and
                   wasm.editor.call("GET", wasm.path + "/export") == archive and
                   wasm.editor.call("GET", wasm.path + "/versions") == history,
                   "Unavailable preflight worker changed the project's version, rows or files")
            version = expression.provision({"resources": [], "functions": {"double": {"expression": "arg0 * 2", "arity": 1}}})
            frozen = expression.editor.call("POST", expression.path + "/freeze", {})
            verify(frozen["mode"] == "production" and frozen["version"] == version, "Expression was not promoted")
            with closing(expression.issue("function:double")) as scoped:
                started = time.monotonic()
                status, answer = post(scoped, expression.path + "/functions/double", {"args": ["21"]})
                elapsed = round(1000 * (time.monotonic() - started), 3)
            verify(status == 200 and answer == {"result": "42"}, "Older worker failed the compatible frozen expression")
            return {"wasm": observations, "unchanged_wasm_project_version": initial["version"],
                    "expression": {"version": version, "mode": frozen["mode"], "http": status,
                                   "result_for_21": answer["result"], "invocation_ms": elapsed}}


def run(core, worker, signer, previous_core=None, previous_worker=None):
    started_utc = datetime.now(timezone.utc).isoformat()
    start = time.monotonic()
    functions = wasm_fixtures()
    binaries = {"core": core, "worker": worker, "signer": signer,
                "previous_core": previous_core, "previous_worker": previous_worker}
    hashes = {name: hashlib.sha256(Path(path).read_bytes()).hexdigest() for name, path in binaries.items() if path}
    mixed_report = mixed_worker(core, previous_worker, functions["double"]) if previous_worker else None
    with TemporaryDirectory(prefix="nexus-abi-preflight-") as tmp:
        directory = Path(tmp)
        private, public = directory / "release.key", directory / "release.pub"
        subprocess.run([signer, "keygen", "-private", private, "-public", public], check=True, timeout=10,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with private_database_core(core, provision_core=previous_core, worker_binary=worker, release_public_key=public) as fixture:
            base = fixture.base
            legacy_report = None
            if previous_core is not None:
                base, legacy_report = upgrade_legacy_project(fixture, hashes["previous_core"], functions["double"])
            p = Project(base, fixture.admin, "function-abi")
            with closing(p.editor), closing(p.deploy):
                prefix = p.path
                definition = {"resources": [{"name": "marks", "fields": [{"name": "title", "type": "text"}]}],
                              "functions": {"double": functions["double"]}}
                p.provision(definition)
                initial = p.editor.call("GET", prefix + "/schema")
                history = p.editor.call("GET", prefix + "/versions")
                row = p.editor.call("POST", p.data("marks"), {"title": "existing"})
                invalid = deepcopy(initial["spec"])
                invalid["functions"]["double"]["arity"] = 2  # Unchanged valid binary exports run(i64) -> i64.
                proposal = {"base_version": initial["version"], "spec": invalid}
                with closing(p.issue("function:double")) as caller:
                    def original_works(state):
                        verify(p.editor.call("GET", prefix + "/schema") == state and
                               p.editor.call("GET", p.data("marks")) == [row], "Definition or existing row changed")
                        verify(caller.call("POST", prefix + "/functions/double", {"args": ["21"]}) == {"result": "42"},
                               "Installed single-argument function stopped working")

                    original_works(initial)
                    bad_plan = post(p.editor, prefix + "/schema/plan", proposal)
                    bad_apply = post(p.editor, prefix + "/schema", proposal)
                    if (bad_plan[0], bad_apply[0]) != (400, 400):
                        version = p.editor.call("GET", prefix + "/schema")["version"]
                        raise AssertionError(f"Valid Wasm declared with wrong arity: plan HTTP {bad_plan[0]}, "
                                             f"apply HTTP {bad_apply[0]}, installed version {version}; "
                                             f"expected two HTTP 400 rejections and version {initial['version']}")
                    plan_error = mismatch("draft plan", bad_plan)
                    apply_error = mismatch("draft apply", bad_apply)
                    original_works(initial)
                    archive = p.editor.call("GET", prefix + "/export")
                    archive["spec"] = invalid
                    destination = Project(base, fixture.admin, "abi-import-target")
                    with closing(destination.editor), closing(destination.deploy):
                        export_path = destination.path + "/export"
                        empty = destination.editor.call("GET", export_path)
                        empty_state = destination.editor.call("GET", destination.path + "/schema")
                        verify(empty_state["version"] == 0 and not empty["records"] and not empty["files"],
                               "Expected a fresh portable import destination")
                        import_error = mismatch("portable import",
                                                post(destination.editor, destination.path + "/import", archive))
                        verify(destination.editor.call("GET", destination.path + "/schema") == empty_state and
                               destination.editor.call("GET", export_path) == empty,
                               "Rejected archive modified the fresh destination's schema, records or files")
                    frozen = p.editor.call("POST", prefix + "/freeze", {})
                    verify(frozen["mode"] == "production", "Expected frozen project")
                    new = deepcopy(initial["spec"])
                    new["functions"].update({"alternate": functions["double"], "deadline": functions["deadline"]})
                    project_id = prefix.rsplit("/", 1)[1]
                    # Both packages bind the same installed digest and version before either submission.
                    rejected = sign(signer, private, directory, "mismatch", project_id, frozen, invalid)
                    approved = sign(signer, private, directory, "correct", project_id, frozen, new)
                    events = audit(p.editor, p)
                    signed_error = mismatch("signed update", release(base, p, rejected))
                    original_works(frozen)
                    verify(p.editor.call("GET", prefix + "/versions") == history and
                           audit(p.editor, p)["release.applied"] == events["release.applied"],
                           "Rejected draft or signed package created history or deployment audit")
                    status, applied = release(base, p, approved)
                    verify(status == 200 and applied["version"] == initial["version"] + 1 and
                           applied["digest"] != frozen["digest"] and applied["spec"]["functions"] == new["functions"],
                           "Valid package signed against the original frozen base failed to install")
                    original_works(applied)
                    with closing(p.issue("function:alternate")) as scoped:
                        result = scoped.call("POST", prefix + "/functions/alternate", {"args": ["-7"]})
                    verify(result == {"result": "-14"}, "New function failed its first normal invocation")
                    after = audit(p.editor, p)
                    verify(after["release.applied"] - events["release.applied"] == 1 and
                           after["function.requested deadline"] == 0, "Unexpected release or deadline invocation audit")
                    report = {"started_utc": started_utc, "binary_sha256": hashes,
                        "verification_elapsed_ms": round(1000 * (time.monotonic() - start), 3),
                        "draft_plan": plan_error, "draft_apply": apply_error,
                        "portable_import": import_error, "unchanged_import_target_version": empty_state["version"],
                        "signed_rejection": signed_error, "unchanged_base_version": frozen["version"],
                        "valid_signed_http": status, "installed_version": applied["version"],
                        "original_result_for_21": "42", "new_result_for_minus_7": result["result"],
                        "deadline_module_declared": True, "deadline_http_invocations": 0, "existing_rows_verified": 1}
                    if legacy_report is not None:
                        report["legacy_upgrade"] = legacy_report
                    if mixed_report is not None:
                        report["mixed_worker"] = mixed_report
                    return fixture.serialize_report(report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--worker", required=True, type=executable)
    parser.add_argument("--signer", required=True, type=executable)
    parser.add_argument("--previous-core", type=executable, help="Provision a legacy ABI declaration with a prior core")
    parser.add_argument("--previous-worker", type=executable, help="Run an independent fixture with a prior worker")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args.core, args.worker, args.signer, args.previous_core, args.previous_worker)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
