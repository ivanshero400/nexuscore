#!/usr/bin/env python3
"""Verify private attachment mirroring and recovery against a local MinIO server."""
import argparse
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib
import http.client
import json
from pathlib import Path
import signal
import time

from files import request
from local_client import Project, local_address
from minio_fixture import local_minio
from run_database_recovery import executable, interrupt, private_database_core


def check(ok, message):
    if not ok:
        raise AssertionError(message)


def expected_error(api, path, status, code):
    result = api.call("POST", path, expect=(status,))
    check(result["error"]["code"] == code, f"Expected {code} on HTTP {status}")


def run(core, minio):
    with local_minio(minio) as remote, private_database_core(core, mirror_env=remote.core_env) as db, ExitStack() as stack:
        projects = [Project(db.base, db.admin, label) for label in ("mirror", "neighbor")]
        for p in projects:
            stack.callback(p.editor.close)
            stack.callback(p.deploy.close)
            p.editor.call("POST", p.path + "/freeze", {})
        source, neighbor = projects
        reader = source.issue("reader")
        stack.callback(reader.close)
        address = local_address(db.base)
        filename = "release-notes.bin"
        content = bytes(range(256)) * 4096

        def upload(project):
            status, _, body = request(address, project.editor.token, "POST",
                                      project.path + "/files?name=" + filename, content)
            check(status == 200, "Test upload failed")
            return json.loads(body)["id"]

        file_id = upload(source)
        path = source.path + "/files/" + file_id
        mirror = path + "/s3/mirror"
        restore = path + "/s3/restore"
        key = "nexuscore/" + source.path.rsplit("/", 1)[1] + "/files/" + file_id
        # Identical file IDs in separate projects must still resolve to distinct remote keys.
        check(upload(neighbor) == file_id, "Content ID changed between projects")
        neighbor_path = neighbor.path + "/files/" + file_id
        neighbor.editor.call("DELETE", neighbor_path)
        reader.call("POST", mirror, expect=(403,))
        reader.call("POST", restore, expect=(403,))
        source.editor.call("POST", mirror)
        source.editor.call("POST", mirror)
        check(remote.read_object(key) == (content, filename), "Remote bytes or filename metadata differ")
        settings = remote.core_env
        with closing(http.client.HTTPConnection(*local_address(settings["NEXUS_S3_ENDPOINT"]), timeout=4)) as anonymous:
            anonymous.request("GET", "/" + settings["NEXUS_S3_BUCKET"] + "/" + key)
            check(anonymous.getresponse().status == 403, "Remote object unexpectedly readable without credentials")
        neighbor.editor.call("POST", neighbor_path + "/s3/restore", expect=(404,))

        remote.stop()
        expected_error(source.editor, mirror, 502, "mirror_unavailable")
        status, _, current = request(address, reader.token, "GET", path)
        check(status == 200 and current == content, "Store outage affected the authoritative attachment")
        source.editor.call("DELETE", path)
        expected_error(source.editor, restore, 502, "mirror_unavailable")
        check(request(address, reader.token, "GET", path)[0] == 404, "Failed restore inserted a row")
        restart = time.monotonic()
        remote.start()
        result = source.editor.call("POST", restore)
        check(result["id"] == file_id and result["size"] == len(content), "Restore changed file identity")
        check(source.editor.call("POST", restore) == result, "Restore replay did not return the original row")
        status, _, current = request(address, reader.token, "GET", path)
        check(status == 200 and current == content, "Recovered attachment differs")
        recovery_ms = round(1000 * (time.monotonic() - restart), 3)

        # Simulate storage-side corruption through an operator write to the owned test bucket.
        altered = b"x" + content[1:]
        remote.replace_object(key, altered, filename)
        check(remote.read_object(key) == (altered, filename), "Independent client did not stage the altered bytes")
        expected_error(source.editor, mirror, 409, "mirror_integrity")
        check(remote.read_object(key) == (altered, filename), "Mirror overwrote a conflicting object")
        source.editor.call("DELETE", path)
        expected_error(source.editor, restore, 409, "mirror_integrity")
        check(request(address, reader.token, "GET", path)[0] == 404, "Corrupt bytes entered project storage")
        remote.replace_object(key, content, "different-name.bin")
        check(remote.read_object(key) == (content, "different-name.bin"), "Incorrect metadata-only fixture")
        expected_error(source.editor, restore, 409, "mirror_integrity")
        check(source.editor.call("GET", source.path + "/files") == [], "Mismatched filename entered storage")
        remote.replace_object(key, content, filename)
        source.editor.call("POST", restore)
        rows = source.editor.call("GET", source.path + "/files")
        check(len(rows) == 1 and rows[0]["id"] == file_id, "Unexpected final file listing")
        status, _, current = request(address, reader.token, "GET", path)
        check(status == 200 and current == content, "Final repaired bytes differ")
        return db.serialize_report({
            "utc": datetime.now(timezone.utc).isoformat(), "s3_service": "MinIO", "version": remote.version,
            "frozen_projects": len(projects), "attachment_bytes": len(content),
            "restored_sha256": hashlib.sha256(current).hexdigest(), "remote_filename_verified": True,
            "unsigned_remote_read_http": 403, "reader_mirror_and_restore_http": 403, "other_project_restore_http": 404,
            "unavailable_mirror_and_restore_http": 502, "restarted_store_restore_verified": True,
            "conflicting_remote_object_preserved": True, "corrupt_restore_http": 409,
            "corrupt_restore_inserted_rows": 0, "mismatched_filename_restore_http": 409,
            "minio_start_to_verified_readback_ms": recovery_ms, "final_repaired_rows": len(rows),
        })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--minio", type=executable, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args.core, args.minio)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
