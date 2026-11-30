#!/usr/bin/env python3
"""Recover two frozen projects to a named PostgreSQL restore point over local HTTP."""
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
from postgres_pitr import physical_pitr
from run_database_recovery import executable, interrupt, private_database_core


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def stock(writer, project, sku, units):
    return writer.call("POST", project.data("stock"), {"sku": sku, "units": units},
                       headers={"Idempotency-Key": sku})


def frozen_project(clients, fixture, label):
    project = Project(fixture.base, fixture.admin, label)
    clients.callback(project.editor.close)
    clients.callback(project.deploy.close)
    project.provision({"resources": [{"name": "stock", "fields": [
        {"name": "sku", "type": "text", "required": True},
        {"name": "units", "type": "integer", "required": True},
    ]}]})
    writer = project.issue("writer")
    clients.callback(writer.close)
    project.editor.call("POST", project.path + "/freeze", {})
    schema = project.editor.call("GET", project.path + "/schema")
    require(schema["mode"] == "production", "Project must be frozen at the recovery point")
    return project, writer, schema


def run(core):
    with private_database_core(core) as fixture, ExitStack() as clients:
        def client(base, token=None):
            api = Api(base, token)
            clients.callback(api.close)
            return api

        first, writer, schema1 = frozen_project(clients, fixture, "stock-before-backup")
        original = stock(writer, first, "part-A", 8)
        with physical_pitr(fixture) as pitr:
            second, other, schema2 = frozen_project(clients, fixture, "stock-after-backup")
            second_row = stock(other, second, "part-B", 4)
            added = stock(writer, first, "part-C", 3)
            revoked = first.editor.call("POST", first.path + "/keys", {"role": "reader"})
            first.editor.call("DELETE", first.path + "/keys/" + revoked["id"])
            attachment = bytes(range(256)) * 1024
            status, _, meta = file_request(local_address(fixture.base), writer.token, "POST",
                                           first.path + "/files?name=inventory.bin", attachment)
            require(status == 200, "Pre-target attachment upload failed")
            file_path = first.path + "/files/" + json.loads(meta)["id"]
            marker = pitr.mark()

            # Commit changes on both sides of the project boundary, then read them
            # back on the source before archiving WAL beyond the named point.
            path = first.data("stock", original["id"])
            writer.call("DELETE", path)
            writer.call("GET", path, expect=(404,))
            second_path = second.data("stock", second_row["id"])
            other.call("PATCH", second_path, {"units": 1})
            require(other.call("GET", second_path)["units"] == 1, "Post-target edit missing on source")
            later = stock(other, second, "after-target", 9)
            require(other.call("GET", second.data("stock", later["id"])) == later,
                    "Post-target insert missing on source")
            status, _, _ = file_request(local_address(fixture.base), writer.token, "DELETE", file_path)
            require(status == 200, "Post-target file deletion failed")
            require(file_request(local_address(fixture.base), writer.token, "GET", file_path)[0] == 404,
                    "Post-target file deletion missing on source")

            archive = pitr.seal()
            fixture.crash()
            error = client(fixture.base).call("GET", "/healthz", expect=(503,))
            require(error["error"]["code"] == "database_unavailable", "Unexpected fenced-source readiness")
            missing = pitr.missing_target()
            started = time.monotonic()
            recovered = pitr.restore()
            base, process = fixture.start_core_on_port(recovered["port"])
            live = client(base, writer.token)
            require(live.call("GET", path) == original, "Record deleted after target was not recovered")
            elapsed_ms = round(1000 * (time.monotonic() - started), 3)

            public = client(base)
            index = public.call("GET", "/v1/guides/index")
            require("backup-recovery" in index["topics"], "Recovery guide is missing from discovery")
            guide = public.call("GET", "/v1/guides/backup-recovery")
            require(guide["security"] and any("{record_id}" in req["path"] for req in guide["requests"]),
                    "Recovery guide is missing a scoped read or its security guidance")
            for project, key, schema, records in (
                    (first, writer.token, schema1, [original, added]),
                    (second, other.token, schema2, [second_row])):
                scoped = client(base, key)
                editor = client(base, project.editor.token)
                require(editor.call("GET", project.path + "/schema") == schema, "Frozen definition differs")
                found = scoped.call("GET", project.data("stock", limit=100))
                require(sorted(found, key=lambda row: row["id"]) == sorted(records, key=lambda row: row["id"]),
                        "Recovered tenant records do not match the named point")
                for record in records:
                    require(stock(scoped, project, record["sku"], record["units"]) == record,
                            "Pre-target idempotency receipt changed")
            client(base, revoked["key"]).call("GET", first.data("stock"), expect=(403,))
            live.call("GET", second.data("stock"), expect=(403,))
            status, _, body = file_request(local_address(base), writer.token, "GET", file_path)
            require(status == 200 and body == attachment, "Recovered attachment bytes differ")
            second_live = client(base, other.token)
            second_live.call("GET", second.data("stock", later["id"]), expect=(404,))
            new = stock(second_live, second, "after-target", 9)
            require(new["id"] != later["id"] and stock(second_live, second, "after-target", 9) == new,
                    "Discarded receipt survived or the replacement write did not replay")
            rows = second_live.call("GET", second.data("stock", limit=100))
            require(len(rows) == 2 and new in rows and second_row in rows, "Replacement write did not persist once")
            require(process.poll() is None, "The restored core exited")
            return fixture.serialize_report({
                "utc": datetime.now(timezone.utc).isoformat(), "database_base_backup": pitr.base_info,
                "restore_point": marker, "wal_archive": archive, "absent_target_trial": missing,
                "named_recovery": {k: v for k, v in recovered.items() if k not in ("port", "container")},
                "source_core_readiness_after_fence": 503,
                "restore_start_to_first_authenticated_read_ms": elapsed_ms,
                "recovery_guide_discovered_over_http": True, "frozen_projects_recovered": 2, "project_created_after_base_backup": True,
                "pre_target_rows_and_idempotency_receipts_matched": 3,
                "post_target_row_delete_undone": True, "post_target_row_edit_undone": True,
                "post_target_row_and_receipt_excluded": True, "replacement_write_replayed_once": True,
                "restored_file_after_post_target_deletion_bytes": len(body),
                "file_sha256": hashlib.sha256(body).hexdigest(),
                "pre_target_revoked_key_http": 403, "cross_project_read_http": 403,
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
