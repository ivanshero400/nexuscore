#!/usr/bin/env python3
"""Run the published pricing function through the real HTTP and MCP interfaces."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import signal
import subprocess
import sys

from local_client import Project
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core


ROOT = Path(__file__).resolve().parents[1]


def mcp_quote(base, project_id, credential):
    protocol = "2025-11-25"
    frames = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": protocol,
         "clientInfo": {"name": "quote-contract", "version": "1"}, "capabilities": {}}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list", "params": {}},
    ]
    for request_id, name, units in ((3, "quote", "3"), (4, "quote", "0"), (5, "other", "3")):
        frames.append({"id": request_id, "method": "tools/call", "params": {
            "name": "run_function", "arguments": {"name": name, "args": [units]}}})
    stdin = "".join(json.dumps({"jsonrpc": "2.0", **frame}) + "\n" for frame in frames)
    process = subprocess.run([sys.executable, str(ROOT / "mcp/server.py")], input=stdin,
                             text=True, capture_output=True, timeout=15,
                             env={"NEXUS_URL": base, "NEXUS_PROJECT_ID": project_id,
                                  "NEXUS_PROJECT_KEY": credential, "PYTHONDONTWRITEBYTECODE": "1"})
    verify(process.returncode == 0, "Local stdio MCP server did not exit successfully")
    replies = [json.loads(line) for line in process.stdout.splitlines()]
    verify([r.get("id") for r in replies] == [1, 2, 3, 4, 5] and all(r.get("jsonrpc") == "2.0" for r in replies),
           "Unexpected MCP response IDs or framing")
    result = [r["result"] for r in replies]
    verify(result[0]["protocolVersion"] == protocol and any(tool["name"] == "run_function" for tool in result[1]["tools"]),
           "MCP negotiation or function tool discovery failed")
    values = [json.loads(r["content"][0]["text"]) for r in result[2:]]
    verify(not result[2].get("isError") and values[0] == {"result": "375"}, "MCP returned an incorrect quote")
    checks = []
    for response, value, expected in zip(result[3:], values[1:], [(422, "function_precondition"), (403, "forbidden")]):
        code = value.get("details", {}).get("error", {}).get("code")
        verify(response.get("isError") is True and (value.get("status"), code) == expected,
               "MCP did not preserve the expected structured function error")
        checks.append({"http": value["status"], "code": code})
    return {"protocol": protocol, "result_for_3": values[0]["result"], "zero": checks[0], "wrong_function": checks[1]}


def run(core, worker):
    spec = json.loads((ROOT / "examples/price-function/spec.json").read_text(encoding="utf-8"))
    with private_database_core(core, worker_binary=worker) as fixture:
        project = Project(fixture.base, fixture.admin, "function-quote")
        with closing(project.editor), closing(project.deploy):
            version = project.provision(spec)
            invoke = project.path + "/functions/quote"
            verify(project.editor.call("POST", invoke, {"args": ["3"]}) == {"result": "375"}, "Incorrect development quote")
            frozen = project.editor.call("POST", project.path + "/freeze", {})
            verify(frozen["mode"] == "production" and frozen["version"] == version, "Freeze changed the function version")
            refused = project.editor.call("POST", project.path + "/schema", {"base_version": version, "spec": spec}, expect=(409,))
            verify(refused["error"]["code"] == "production_frozen", "Frozen direct edit did not require a signed release")
            with closing(project.issue("function:quote")) as scoped, closing(project.issue("reader")) as reader:
                quote = scoped.call("POST", invoke, {"args": ["3"]})
                verify(quote == {"result": "375"}, "Incorrect frozen HTTP quote")
                zero = scoped.call("POST", invoke, {"args": ["0"]}, expect=(422,))
                verify(zero["error"]["code"] == "function_precondition", "Incorrect zero-quantity HTTP error")
                checks = [(reader, "POST", invoke, {"args": ["3"]}),
                          (scoped, "POST", project.path + "/functions/other", {"args": ["3"]}),
                          (scoped, "GET", project.path + "/keys", None)]
                for client, method, path, body in checks:
                    denied = client.call(method, path, body, expect=(403,))
                    verify(denied["error"]["code"] == "forbidden", "Unexpected scoped credential error")
                mcp = mcp_quote(fixture.base, project.path.rsplit("/", 1)[1], scoped.token)
                verify(project.editor.call("GET", project.path + "/schema") == frozen, "Calls changed the frozen definition")
        return fixture.serialize_report({
            "project_mode": frozen["mode"], "schema_version": version,
            "http": {"result_for_3": quote["result"], "zero": {"http": 422, "code": zero["error"]["code"]},
                     "reader_invoke_http": 403, "wrong_function_http": 403, "key_management_http": 403,
                     "frozen_edit_http": 409}, "mcp": mcp,
        })


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--core", required=True, type=executable)
    cli.add_argument("--worker", required=True, type=executable)
    cli.add_argument("--output", type=Path)
    opts = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = run(opts.core, opts.worker)
    if opts.output:
        opts.output.write_text(report, encoding="utf-8")
    print(report, end="")
