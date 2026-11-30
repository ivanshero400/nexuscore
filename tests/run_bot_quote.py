#!/usr/bin/env python3
"""Run the documented quote through a local bot client, MCP, core and isolated worker."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from local_client import Project
from run_database_recovery import executable, interrupt, private_database_core

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "integrations" / "telegram"))
from adapter import Settings, Transport, poll_once


def run(core, worker):
    with TemporaryDirectory(prefix="nexus-bot-worker-") as directory:
        installed = Path(directory) / "worker"
        shutil.copy2(worker, installed)
        exercise(core, installed)


def exercise(core, installed):
    spec = json.loads((ROOT / "examples/price-function/spec.json").read_text())
    with private_database_core(core, worker_binary=str(installed)) as fixture:
        project = Project(fixture.base, fixture.admin, "bot-quote")
        with closing(project.editor), closing(project.deploy):
            project.provision(spec)
            project.editor.call("POST", project.path + "/freeze", {})
            with closing(project.issue("function:quote")) as scoped:
                project_id = project.path.rsplit("/", 1)[1]
                config = Settings.load({"TELEGRAM_BOT_TOKEN": "1:" + "x" * 32,
                                        "TELEGRAM_ALLOWED_USER_IDS": "125", "NEXUS_URL": fixture.base,
                                        "NEXUS_PROJECT_ID": project_id, "NEXUS_FUNCTION_NAME": "quote",
                                        "NEXUS_FUNCTION_KEY": scoped.token})
                transport = Transport(config)
                def message(n, user, units):
                    return {"update_id": n, "message": {"from": {"id": user, "is_bot": False},
                            "chat": {"id": user, "type": "private"}, "text": "/command " + units}}
                updates = [message(1, 125, "3"), message(2, 900, "3"), message(3, 125, "0")]
                with patch.object(transport, "updates", return_value=updates), patch.object(transport, "reply") as reply:
                    offset = poll_once(transport, config.users)
                    reply.assert_called_once_with(125, "375")
                    if offset != 4:
                        raise AssertionError("Unexpected update offset")
                # Remove only the disposable worker. Restore it at the bot's
                # first backoff and check that the pending update is completed.
                offline = installed.with_suffix(".offline")
                installed.rename(offline)
                def restore_worker(delay):
                    if delay < 1 or not offline.exists():
                        raise AssertionError("Unexpected worker retry")
                    offline.rename(installed)

                with patch.object(transport, "updates", return_value=[message(4, 125, "4")]), \
                     patch.object(transport, "reply") as recovered_reply:
                    offset = poll_once(transport, config.users, offset=offset, sleep=restore_worker)
                    if offline.exists():
                        raise AssertionError("Bot advanced past the valid quote without retrying the worker outage")
                    recovered_reply.assert_called_once_with(125, "500")
                    if offset != 5:
                        raise AssertionError("Recovered update offset was not advanced")
                scoped.call("GET", project.path + "/keys", expect=(403,))
                calls = [
                    {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26",
                        "clientInfo": {"name": "quote-check", "version": "1"}, "capabilities": {}}},
                    {"id": 2, "method": "tools/call", "params": {"name": "run_function",
                                                                 "arguments": {"name": "quote", "args": ["3"]}}}
                ]
                frames = "".join(json.dumps(dict(c, jsonrpc="2.0")) + "\n" for c in calls)
                proc = subprocess.run([sys.executable, str(ROOT / "mcp/server.py")], input=frames, text=True,
                    capture_output=True, check=True, timeout=12, env={**os.environ, "NEXUS_URL": fixture.base,
                    "NEXUS_PROJECT_ID": project_id, "NEXUS_PROJECT_KEY": scoped.token})
                responses = [json.loads(line) for line in proc.stdout.splitlines()]
                if json.loads(responses[1]["result"]["content"][0]["text"]) != {"result": "375"}:
                    raise AssertionError("MCP returned an unexpected quote")
                print("PASS quotes of 375 and 500, single reply after worker recovery, scoped admin denial and MCP quote of 375")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--core", required=True, type=executable)
    cli.add_argument("--worker", required=True, type=executable)
    opts = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    run(opts.core, opts.worker)
