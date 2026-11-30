#!/usr/bin/env python3
"""Verify a frozen project's data and receipts after physical standby promotion."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import signal
import time

from files import request as file_request
from local_client import Api, Project, local_address
from postgres_standby import standby
from run_database_recovery import executable, interrupt, private_database_core


def check(value, message):
    if not value:
        raise AssertionError(message)


def insert(writer, project, label):
    return writer.call("POST", project.data("receipts"), {"label": label},
                       headers={"Idempotency-Key": label})


def run(core):
    with private_database_core(core) as fixture, ExitStack() as clients:
        spec = {"resources": [{"name": "receipts", "fields": [
            {"name": "label", "type": "text", "required": True}]}]}

        def new_project(label):
            project = Project(fixture.base, fixture.admin, label)
            clients.callback(project.editor.close)
            clients.callback(project.deploy.close)
            project.provision(spec)
            writer = project.issue("writer")
            clients.callback(writer.close)
            project.editor.call("POST", project.path + "/freeze", {})
            schema = project.editor.call("GET", project.path + "/schema")
            check(schema["mode"] == "production", "Project was not frozen")
            return project, writer, schema

        def client(base, key):
            api = Api(base, key)
            clients.callback(api.close)
            return api

        first, writer, first_schema = new_project("before-basebackup")
        initial = insert(writer, first, "base-copy")
        with standby(fixture) as replica:
            replica.wait_replayed()
            settings = replica.enable_sync_apply()
            check(settings["synchronous_commit"] == "remote_apply" and settings["sync_state"] == "sync",
                  "Synchronous remote apply was not established")
            second, other_writer, second_schema = new_project("created-while-streaming")
            other_record = insert(other_writer, second, "streamed-project")
            revoked = first.editor.call("POST", first.path + "/keys", {"role": "reader"})
            first.editor.call("DELETE", first.path + "/keys/" + revoked["id"])
            attachment = bytes(range(256)) * 1024
            status, _, meta = file_request(local_address(fixture.base), writer.token, "POST",
                                           first.path + "/files?name=promotion.bin", attachment)
            check(status == 200, "Attachment write failed")
            file_id = json.loads(meta)["id"]

            records = [initial] + [insert(writer, first, f"streamed-{n}") for n in range(12)]
            check(replica.sync_apply_active(), "Standby was not synchronous before the final write")
            last = insert(writer, first, "last-ack")
            # No replay wait or standby query between this acknowledgment and the crash.
            started = time.monotonic()
            fixture.crash()
            original_health = client(fixture.base, None)
            original_error = original_health.call("GET", "/healthz", expect=(503,))
            check(original_error["error"]["code"] == "database_unavailable", "Unexpected old-primary status")
            promoting = time.monotonic()
            replica.promote()
            promoted = time.monotonic()
            base, process = fixture.start_core_on_port(replica.port)
            live = client(base, writer.token)
            check(live.call("GET", first.data("receipts", last["id"])) == last,
                  "The last acknowledged record did not survive promotion")
            first_read = time.monotonic()
            records.append(last)
            for project, key, schema, expected in (
                    (first, writer.token, first_schema, records),
                    (second, other_writer.token, second_schema, [other_record])):
                editor = client(base, project.editor.token)
                scoped = client(base, key)
                check(editor.call("GET", project.path + "/schema") == schema, "Frozen definition changed")
                result = scoped.call("GET", project.data("receipts", limit=100))
                check(sorted(result, key=lambda r: r["id"]) == sorted(expected, key=lambda r: r["id"]),
                      "The record IDs or payloads changed after promotion")
                for record in expected:
                    check(insert(scoped, project, record["label"]) == record, "Replay receipt changed")
            client(base, revoked["key"]).call("GET", first.data("receipts"), expect=(403,))
            live.call("GET", second.data("receipts"), expect=(403,))
            status, _, payload = file_request(local_address(base), writer.token, "GET",
                                              first.path + "/files/" + file_id)
            check(status == 200 and payload == attachment, "Recovered file bytes differ")
            fresh = insert(live, first, "after-promotion")
            check(insert(live, first, "after-promotion") == fresh, "New receipt not stable")
            verified = live.call("GET", first.data("receipts", limit=100))
            check(len(verified) == len(records) + 1 and fresh in verified, "Final row count differs")
            check(process.poll() is None, "New core exited")

            return fixture.serialize_report({
                "utc": datetime.now(timezone.utc).isoformat(),
                "replication": "physical streaming, synchronous_commit=remote_apply",
                "old_primary_exit_signal": "SIGKILL", "old_core_health_http": 503,
                "post_ack_replay_wait": False,
                "frozen_projects": 2, "project_created_after_basebackup": True,
                "pre_crash_records_and_replays_verified": len(records) + 1,
                "last_ack_preserved": True, "new_write_and_replay_verified": True,
                "file_bytes_verified": len(attachment), "file_sha256": hashlib.sha256(payload).hexdigest(),
                "revoked_key_http": 403, "cross_project_read_http": 403,
                "promotion_call_ms": round(1000 * (promoted - promoting), 3),
                "kill_command_to_verified_read_ms": round(1000 * (first_read - started), 3),
            })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args.core)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
