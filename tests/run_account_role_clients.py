#!/usr/bin/env python3
"""Verify named account-role management through the shipped SDKs and MCP on disposable PostgreSQL."""

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory

from local_client import Project
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_session_roles import definition, member

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
from nexuscore import NexusClient, NexusError


def rpc(env, calls, *, read_only=False):
    init = {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "role-check", "version": "1"}}
    frames = [("initialize", init), *calls]
    wire = "".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n"
                   for i, (method, params) in enumerate(frames, 1))
    args = [sys.executable, str(ROOT / "mcp" / "server.py")]
    if read_only:
        args.append("--read-only")
    run = subprocess.run(args, input=wire, env=env, capture_output=True, check=True, timeout=30, text=True)
    replies = [json.loads(line) for line in run.stdout.splitlines()]
    verify([r["id"] for r in replies] == list(range(1, len(frames) + 1)), "Missing or unexpected MCP reply")
    verify(replies[0]["result"]["serverInfo"]["name"] == "nexuscore", "Expected a project MCP session")
    return replies[1:]


def tool(name, user, **args):
    return "tools/call", {"name": name, "arguments": {"user_id": user, **args}}


def result(reply, error=False):
    body = reply["result"]
    verify(bool(body.get("isError")) == error, "Unexpected MCP tool status")
    return json.loads(body["content"][0]["text"])


TS_CHECK = """
import assert from 'node:assert/strict';
import {NexusClient} from './sdk/typescript/index.ts';
const {NEXUS_URL, NEXUS_PROJECT_ID, NEXUS_PROJECT_KEY, TEST_USER_ID} = process.env;
const editor = new NexusClient(NEXUS_URL, NEXUS_PROJECT_ID, NEXUS_PROJECT_KEY);
const assigned = role => ({user_id: TEST_USER_ID, role});
assert.deepEqual(await editor.getAccountRole(TEST_USER_ID), assigned('reviewer'));
assert.deepEqual(await editor.listRoleReviews({limit: 1, after: TEST_USER_ID}), {items: [], next_cursor: null});
assert.throws(() => editor.listRoleReviews({after: '../other'}));
assert.throws(() => editor.listRoleReviews({limit: 101}));
assert.deepEqual(await editor.setAccountRole(TEST_USER_ID, 'seller'), assigned('seller'));
assert.deepEqual(await editor.revokeAccountRole(TEST_USER_ID), assigned(null));
assert.deepEqual(await editor.getAccountRole(TEST_USER_ID), assigned(null));
assert.throws(() => editor.getAccountRole('../other'));
"""


def run(core):
    with private_database_core(core) as fixture, TemporaryDirectory() as tmp, ExitStack() as stack:
        project = Project(fixture.base, fixture.admin, "sdk-role-market")
        stack.callback(project.editor.close)
        stack.callback(project.deploy.close)
        project.provision(definition(True))
        project.editor.call("POST", project.path + "/freeze", {})
        project_id = project.path.rsplit("/", 1)[1]
        setup, _ = fixture.start_passkey_replica([project_id], "https://localhost:9443", Path(tmp))
        user, (session, _) = member(stack, setup, Path(tmp), project, fixture.base)
        editor = NexusClient(fixture.base, project_id, project.editor.token)
        cleared = {"user_id": user, "role": None}
        seller = {"user_id": user, "role": "seller"}
        reviewer = {"user_id": user, "role": "reviewer"}
        editor_paths = project.editor.call("GET", project.path + "/openapi")["paths"]
        review_route = "/role-reviews"
        verify(editor_paths[review_route]["get"]["operationId"] == "list_role_reviews", "Editor cannot discover review API")
        for client in (session, project.deploy):
            paths = client.call("GET", project.path + "/openapi")["paths"]
            verify(review_route not in paths and "/users/{user}/role" not in paths, "Review management disclosed in client contract")
        empty_page = {"items": [], "next_cursor": None}
        verify(editor.list_role_reviews() == empty_page, "Fresh project should have no pending reviews")
        verify(editor.get_account_role(user) == cleared, "Expected an unassigned account")
        verify(editor.set_account_role(user, "seller") == seller, "Python SDK assignment failed")
        session.call("GET", project.data("catalog"))
        verify(editor.revoke_account_role(user) == editor.get_account_role(user) == cleared, "Python revocation failed")
        session.call("GET", project.data("catalog"), expect=(403,))

        env = {**os.environ, "NEXUS_URL": fixture.base, "NEXUS_PROJECT_ID": project_id,
               "NEXUS_PROJECT_KEY": project.editor.token}
        get = tool("get_account_role", user)
        put = tool("set_account_role", user, role="reviewer")
        delete = tool("revoke_account_role", user)
        reviews = ("tools/call", {"name": "list_role_reviews", "arguments": {"limit": 1}})
        updated, read, revoked, reassigned = rpc(env, [put, get, delete, put])
        verify([result(x) for x in (updated, read, revoked, reassigned)] == [reviewer, reviewer, cleared, reviewer],
               "MCP editor role operations disagreed")
        catalog, read, page, refuse_set, refuse_delete = rpc(env, [("tools/list", {}), get, reviews, put, delete], read_only=True)
        names = {item["name"] for item in catalog["result"]["tools"]}
        verify({"get_account_role", "list_role_reviews"} <= names and names.isdisjoint({"set_account_role", "revoke_account_role"}),
               "Unexpected membership tools in read-only discovery")
        verify(result(page) == empty_page, "Read-only editor did not receive the review page")
        verify(result(read) == reviewer and all(x["error"]["code"] == -32602 for x in (refuse_set, refuse_delete)),
               "Unexpected read-only tool dispatch")
        denied = rpc({**env, "NEXUS_PROJECT_KEY": session.token}, [get, put, delete])
        verify(all(result(x, error=True)["status"] == 403 for x in denied), "A session could manage membership")
        denied_page, = rpc({**env, "NEXUS_PROJECT_KEY": session.token}, [reviews], read_only=True)
        review_status = result(denied_page, error=True)["status"]
        verify(review_status == 403, "A session could list membership reviews")
        verify(editor.get_account_role(user) == reviewer, "Read-only or denied calls changed the assignment")

        subprocess.run(["node", "--input-type=module", "-"], input=TS_CHECK, text=True, cwd=ROOT,
                       env={**env, "TEST_USER_ID": user}, capture_output=True, timeout=30, check=True)
        verify(editor.get_account_role(user) == cleared, "TypeScript revocation was not visible to Python")
        try:
            NexusClient(fixture.base, project_id, session.token).set_account_role(user, "seller")
        except NexusError as exc:
            verify(exc.status == 403, "Unexpected error for a session credential")
        else:
            raise AssertionError("End-user session assigned itself a role")
        session.call("GET", project.data("catalog"), expect=(403,))
        return {"status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
                "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(), "project_mode": "production",
                "python": ["get", "set", "revoke"], "typescript": ["get", "set", "revoke"],
                "typescript_node": subprocess.check_output(["node", "--version"], text=True).strip(),
                "mcp_editor": ["get", "set", "revoke"], "mcp_session_statuses": [403, 403, 403],
                "mcp_read_only_denied_tools": ["set_account_role", "revoke_account_role"],
                "role_reviews": {"openapi_visible_only_to_editor_among_tested_clients": True, "python_editor": "empty_page", "typescript_editor": "empty_page",
                                 "mcp_read_only_editor": "empty_page", "mcp_session_status": review_status},
                "revocation_observed_by_existing_session": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = json.dumps(run(args.core), indent=2) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
