#!/usr/bin/env python3
"""Compare a frozen bookstore's selected HTTP functions with the exported Flask service."""

import argparse
from contextlib import closing, contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import selectors
import signal
import socket
import subprocess
import sys
import tempfile

from local_client import Project, local_address
from releases import verify
from restart import stop
from run_database_recovery import executable, interrupt, private_database_core
from run_queue_recovery import local_docker


ROOT = Path(__file__).resolve().parents[1]
EXPORTER = ROOT / "sdk/standalone/export_flask.py"
MAX_I64 = str(2**63 - 1)
MIN_I64 = str(-(2**63))
SPEC = {
    "resources": [{"name": "books", "fields": [
        {"name": "private_catalog_title", "type": "text", "required": True},
        {"name": "unit_price", "type": "integer", "required": True},
    ]}],
    "functions": {
        "quote": {"arity": 2, "expression": "require(arg1 > 0, choose(arg1 >= 3, arg0 * arg1 - arg0 * arg1 / 10, arg0 * arg1))"},
        "fee": {"arity": 0, "expression": "125"},
        "unselected_bookkeeping": {"arity": 0, "expression": "987654321"},
    },
}


def arguments(*args):
    return json.dumps({"args": list(args)}, separators=(",", ":")).encode("ascii")


# Each case names the credential separately from the requested function.
CASES = (
    ("unit_price", "quote", "quote", arguments("125", "1"), 200, "125"),
    ("quantity_discount", "quote", "quote", arguments("125", "3"), 200, "338"),
    ("signed_decimal", "quote", "quote", arguments("+00125", "01"), 200, "125"),
    ("signed_min", "quote", "quote", arguments(MIN_I64, "1"), 200, MIN_I64),
    ("signed_max", "quote", "quote", arguments(MAX_I64, "1"), 200, MAX_I64),
    ("arithmetic_overflow", "quote", "quote", arguments(MAX_I64, "2"), 422, "function_arithmetic"),
    ("empty_order", "quote", "quote", arguments("125", "0"), 422, "function_precondition"),
    ("fee_empty_array", "fee", "fee", arguments(), 200, "125"),
    ("body_at_limit", "fee", "fee", arguments().ljust(4096), 200, "125"),
    ("body_over_limit", "fee", "fee", arguments().ljust(4097), 400, "invalid_request"),
    ("wrong_arity", "quote", "quote", arguments("125"), 400, "invalid_arguments"),
    ("wrong_scalar_type", "quote", "quote", arguments(125, "2"), 400, "invalid_arguments"),
    ("out_of_range", "quote", "quote", arguments(str(2**63), "1"), 400, "invalid_arguments"),
    ("wrong_case", "fee", "fee", b'{"Args":[]}', 400, "invalid_arguments"),
    ("duplicate_member", "fee", "fee", b'{"args":[],"args":[]}', 400, "invalid_arguments"),
    ("unknown_member", "fee", "fee", b'{"args":[],"count":0}', 400, "invalid_arguments"),
    ("invalid_json", "fee", "fee", b'{"args":', 400, "invalid_arguments"),
    ("quote_token_for_fee", "quote", "fee", arguments(), 403, "forbidden"),
    ("fee_token_for_quote", "fee", "quote", arguments("125", "1"), 403, "forbidden"),
)


def request(base, path, token, body=None):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        headers["Content-Type"] = "application/json"
    with closing(http.client.HTTPConnection(*local_address(base), timeout=5)) as connection:
        connection.request("GET" if body is None else "POST", path, body=body, headers=headers)
        response = connection.getresponse()
        return response.status, response.headers, response.read()


def check_call(base, path, token, body, expected_status, expected_value, version):
    status, headers, raw = request(base, path, token, body)
    verify(status == expected_status, f"{path} returned HTTP {status}, expected {expected_status}")
    verify(headers.get_content_type() == "application/json", "Unexpected response media type")
    payload = json.loads(raw)
    actual_version = headers.get("Nexus-Definition-Version")
    if status == 200:
        verify(payload == {"result": expected_value} and actual_version == str(version),
               f"{path} returned an incorrect result or definition version")
        return {"http": status, "result": expected_value, "definition_version": actual_version}
    verify(isinstance(payload, dict) and set(payload) == {"error"}, "Unexpected error envelope")
    error = payload["error"]
    verify(isinstance(error, dict) and set(error) == {"code", "message"} and
           error["code"] == expected_value and isinstance(error["message"], str) and error["message"].strip(),
           f"{path} returned an incorrect error code or structure")
    verify(actual_version is None, "An error response exposed a successful definition version")
    return {"http": status, "code": expected_value}


def suite(base, path, keys, version):
    checks = {}
    for label, role, name, body, status, value in CASES:
        checks[label] = check_call(base, f"{path}/functions/{name}", keys[role], body, status, value, version)
    return checks


def clean_env():
    return {**{k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT") if k in os.environ},
            "PYTHONDONTWRITEBYTECODE": "1"}


def export(path, project_id, source_args, env):
    command = [sys.executable, str(EXPORTER), *source_args, "--project-id", project_id,
               "--function", "quote", "--function", "fee", "--out", str(path)]
    child = subprocess.run(command, env=env, cwd=path.parent, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=25)
    verify(child.returncode == 0, f"Standalone exporter exited with status {child.returncode}")


def inspect_bundle(path, excluded, *, entrypoint="app.py"):
    files = {}
    for file in sorted(path.rglob("*")):
        verify(not file.is_symlink(), "Bundle must contain regular files and directories")
        if file.is_dir():
            continue
        verify(file.is_file(), "Unexpected generated file type")
        content = file.read_bytes()
        verify(all(value.encode() not in content for value in excluded),
               f"Source credentials, unselected definitions or catalog data found in {file.name}")
        files[str(file.relative_to(path))] = hashlib.sha256(content).hexdigest()
    verify(entrypoint in files, "Missing generated application entry point")
    return files


@contextmanager
def flask_app(python, artifact, key_file):
    # Let the OS allocate and bind the port before announcing it to the test.
    launcher = ("from app import app\nfrom werkzeug.serving import make_server\n"
                "server = make_server('127.0.0.1', 0, app)\n"
                "print(server.server_port, flush=True)\nserver.serve_forever()\n")
    proc = subprocess.Popen([python, "-c", launcher], cwd=artifact,
                            env={**clean_env(), "NEXUS_EXPORT_KEYS_FILE": str(key_file)},
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(proc.stdout, selectors.EVENT_READ)
            verify(ready.select(12), "Generated Flask service did not announce its loopback port")
            port = proc.stdout.readline().strip()
            verify(port.isdigit() and 0 < int(port) <= 65535, "Generated Flask service failed during startup")
        yield f"http://127.0.0.1:{port.decode('ascii')}"
    finally:
        stop(proc)
        proc.stdout.close()


def run(core, worker, python):
    with tempfile.TemporaryDirectory(prefix="nexus-flask-contract-") as temp:
        work = Path(temp)
        artifact = work / "export"
        live_artifact = work / "live-export"
        snapshot = work / "frozen-schema.json"
        title = "private-title-" + secrets.token_hex(12)
        with private_database_core(core, worker_binary=worker) as fixture:
            project = Project(fixture.base, fixture.admin, "bookstore")
            with closing(project.editor), closing(project.deploy):
                version = project.provision(SPEC)
                project_id = project.path.rsplit("/", 1)[1]
                row = project.editor.call("POST", project.data("books"), {"private_catalog_title": title, "unit_price": 125})
                verify(project.editor.call("GET", project.data("books", row["id"]))["private_catalog_title"] == title,
                       "Could not verify the source bookstore row")
                frozen = project.editor.call("POST", project.path + "/freeze", {})
                fetched = project.editor.call("GET", project.path + "/schema")
                verify(frozen == fetched and frozen["mode"] == "production" and frozen["version"] == version,
                       "Export source is not the current frozen schema")
                snapshot.write_text(json.dumps(fetched), encoding="utf-8")
                with closing(project.issue("function:quote")) as quote, closing(project.issue("function:fee")) as fee:
                    source_keys = {"quote": quote.token, "fee": fee.token}
                    original = suite(fixture.base, project.path, source_keys, version)
                    excluded = [fixture.admin, project.editor.token, project.deploy.token, *source_keys.values(),
                                title, row["id"], "private_catalog_title", "unselected_bookkeeping", "987654321"]
                    export(artifact, project_id, ["--schema", str(snapshot)], clean_env())
                    export(live_artifact, project_id, ["--url", fixture.base],
                           {**clean_env(), "NEXUS_PROJECT_KEY": project.editor.token})
                    manifest = json.loads((artifact / "manifest.json").read_text(encoding="utf-8"))
                    expected_functions = {name: SPEC["functions"][name] for name in source_keys}
                    verify(manifest == {"format": "nexuscore.flask-functions.v1", "project_id": project_id,
                                        "definition_version": version, "definition_digest": frozen["digest"],
                                        "functions": expected_functions},
                           "The exported manifest differs from the selected frozen definitions")
                    files = inspect_bundle(artifact, excluded)
                    verify(files == inspect_bundle(live_artifact, excluded), "Online and offline generated files differ")
        # Both source services are gone before any generated process is launched.
        verify(fixture.process.poll() is not None, "Fixture core still running")
        with socket.socket() as sock:
            sock.settimeout(1)
            verify(sock.connect_ex(local_address(fixture.base)) != 0, "Source HTTP listener still available")
        db = subprocess.check_output([*local_docker(), "ps", "--all", "--quiet", "--filter",
                                      "id=" + fixture.container], timeout=10)
        verify(not db.strip(), "Source database container still exists")
        snapshot.unlink()
        keys = {name: secrets.token_hex(32) for name in source_keys}
        key_file = work / "keys.json"
        with open(key_file, "x", encoding="utf-8",
                  opener=lambda path, flags: os.open(path, flags, 0o600)) as private:
            json.dump(keys, private)
        path = project.path
        other_id = ("0" if project_id[0] != "0" else "1") + project_id[1:]
        with flask_app(python, artifact, key_file) as base:
            independent = suite(base, path, keys, version)
            verify(original == independent, "Generated function HTTP contract differs from the source")
            controls = {}
            for label, test_path, token, body, status, value in (
                ("no_token", path + "/functions/fee", None, arguments(), 401, "unauthorized"),
                ("source_token", path + "/functions/quote", source_keys["quote"], arguments("125", "1"), 403, "forbidden"),
                ("unselected_function", path + "/functions/unselected_bookkeeping", keys["fee"], arguments(), 403, "forbidden"),
                ("unknown_project", f"/v1/projects/{other_id}/functions/fee", keys["fee"], arguments(), 403, "forbidden"),
            ):
                controls[label] = check_call(base, test_path, token, body, status, value, version)
            status, _, _ = request(base, path + "/data/books", keys["quote"])
            verify(status == 404, "Generated artifact exposes a catalog route")
            controls["catalog_route"] = {"http": status}
        with flask_app(python, artifact, key_file) as base:
            restarted = suite(base, path, keys, version)
            verify(restarted == original, "Restart changed the generated service contract")
        report = {"source_mode": frozen["mode"], "schema_version": version, "selected_functions": ["quote", "fee"],
                  "artifact_files": sorted(files), "online_offline_files_identical": True,
                  "source_core_stopped": True, "source_database_removed": True, "source_credentials_and_catalog_excluded": True,
                  "differential_cases": original, "standalone_controls": controls, "restart_cases_passed": len(restarted)}
        return fixture.serialize_report(report)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--core", required=True, type=executable)
    cli.add_argument("--worker", required=True, type=executable)
    # Keep the venv path intact even if its interpreter is a symlink.
    cli.add_argument("--python", required=True, type=os.path.abspath, help="Flask virtualenv Python executable")
    cli.add_argument("--output", type=Path)
    opts = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = run(opts.core, opts.worker, opts.python)
    if opts.output:
        opts.output.write_text(report, encoding="utf-8")
    print(report, end="")
