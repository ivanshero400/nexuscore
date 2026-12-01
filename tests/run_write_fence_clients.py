#!/usr/bin/env python3
"""Check the source write fence through both SDKs and stdio MCP on a disposable core."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess

from local_client import Project
from releases import verify
from run_account_role_clients import NexusClient, ROOT, result, rpc
from run_database_recovery import executable, interrupt, private_database_core


TS_ACQUIRE = """
import assert from 'node:assert/strict';
import {NexusClient, NexusError} from './sdk/typescript/index.ts';
const {NEXUS_URL, NEXUS_PROJECT_ID, NEXUS_PROJECT_KEY} = process.env;
const client = new NexusClient(NEXUS_URL, NEXUS_PROJECT_ID, NEXUS_PROJECT_KEY);
const initial = await client.writeFence();
assert.equal(initial.active, false);
assert.equal(initial.generation, 0);
assert.equal(initial.fence_id, '');
const definition = await client.schema();
const acquire = {
  active: true, expected_generation: initial.generation,
  definition_version: definition.version, definition_digest: definition.digest,
};
const active = await client.setWriteFence(acquire);
assert.deepEqual(await client.writeFence(), active);
assert.match(active.fence_id, /^[a-f0-9]{32}$/);
const release = {...acquire, expected_generation: active.generation, active: false, fence_id: active.fence_id};
const conflict = err => err instanceof NexusError && err.status === 409 && err.details.error.code === 'fence_conflict';
await assert.rejects(client.setWriteFence({...release, expected_generation: initial.generation}), conflict);
const wrongId = (active.fence_id[0] === '0' ? '1' : '0') + active.fence_id.slice(1);
await assert.rejects(client.setWriteFence({...release, fence_id: wrongId}), conflict);
process.stdout.write(JSON.stringify(active));
"""


def run(core):
    with private_database_core(core) as fixture, ExitStack() as stack:
        project = Project(fixture.base, fixture.admin, "write-fence-clients")
        stack.callback(project.editor.close)
        stack.callback(project.deploy.close)
        project.provision({"resources": [{"name": "books", "fields": [{"name": "title", "type": "text"}]}]})
        project.editor.call("POST", project.path + "/freeze", {})
        project_id = project.path.split("/")[-1]
        env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
        env.update(NEXUS_URL=fixture.base, NEXUS_PROJECT_ID=project_id, NEXUS_PROJECT_KEY=project.editor.token)
        acquired = json.loads(subprocess.run(["node", "--input-type=module", "-"], env=env, cwd=ROOT, input=TS_ACQUIRE,
                                             capture_output=True, timeout=30, text=True, check=True).stdout)
        python = NexusClient(fixture.base, project_id, project.editor.token)
        verify(acquired["active"] is True and acquired["generation"] == 1 and acquired == python.write_fence(),
               "The TypeScript change was not visible to Python")

        read = ("tools/call", {"name": "write_fence"})
        write = ("tools/call", {"name": "set_write_fence"})
        resource = ("resources/read", {"uri": "nexus://project/write-fence"})
        for read_only in (False, True):
            listing, status, metadata, unrecognized, rejected_args = rpc(
                env, [("tools/list", {}), read, resource, write,
                      ("tools/call", {"name": "write_fence", "arguments": {"active": False}})], read_only=read_only)
            tools = {tool["name"]: tool for tool in listing["result"]["tools"]}
            verify(tools["write_fence"]["annotations"]["readOnlyHint"] and "set_write_fence" not in tools,
                   "Unexpected MCP fence tool catalog")
            verify(result(status) == acquired and json.loads(metadata["result"]["contents"][0]["text"]) == acquired,
                   "MCP reads differ from the committed fence")
            verify(unrecognized["error"]["code"] == rejected_args["error"]["code"] == -32602,
                   "Unexpected MCP dispatch accepted a mutation")
        denied, denied_resource = rpc({**env, "NEXUS_PROJECT_KEY": project.deploy.token}, [read, resource], read_only=True)
        denied_status = result(denied, error=True)["status"]
        verify(denied_status == 403 and denied_resource["error"]["code"] == -32001, "Deployment MCP read the fence")

        verify(python.write_fence() == acquired, "MCP checks changed the source fence")
        released = python.set_write_fence(acquired["generation"], False, acquired["definition_version"],
                                          acquired["definition_digest"], acquired["fence_id"])
        final, = rpc(env, [read], read_only=True)
        verify(released["active"] is False and released["generation"] == 2 and released["fence_id"] == "" and result(final) == released,
               "MCP did not observe the explicit Python release")
        return {"status": "passed", "binary_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
                "node": subprocess.check_output(["node", "--version"], text=True).strip(),
                "typescript_acquire_generation": acquired["generation"], "stale_typescript_release_http": 409,
                "same_generation_wrong_fence_id_http": 409,
                "python_release_generation": released["generation"], "deploy_mcp_read_http": denied_status,
                "mcp_status_matches_sdk": True, "mcp_transition_available": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = json.dumps(run(args.core), indent=2) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
