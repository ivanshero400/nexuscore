#!/usr/bin/env python3
"""Exercise portable imports with an active sign-in flow and an interrupted HTTP response."""

import argparse
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time

from files import request as file_request
from local_client import Api, Project, local_address
from lost_response import drop_committed_response
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_queue_recovery import local_docker


def flow_probe(docker, fixture, project_id, challenge, *, expire=False):
    """Inspect the single synthetic flow; optionally move only its expiry into the past."""
    if not re.fullmatch("[a-f0-9]{24}", project_id):
        raise AssertionError("Unexpected disposable project identifier")
    digest = hashlib.sha256(challenge.encode()).hexdigest()
    row = f"digest=decode('{digest}','hex') AND kind='passkey_login'"
    if expire:
        statement = (f"WITH changed AS (UPDATE nexus.auth_passkey_flow SET expires_at=clock_timestamp()-interval '1 second' "
                     f"WHERE {row} AND expires_at>clock_timestamp() RETURNING 1) SELECT count(*) FROM changed;")
    else:
        # Hash the entire row, including the private ceremony state and expiration, inside
        # PostgreSQL. Only its count and fingerprint reach this temporary test process.
        statement = (f"BEGIN READ ONLY; SELECT count(*), coalesce(min(encode(sha256(convert_to(to_jsonb(f)::text,"
                     f"'UTF8')),'hex')),'') FROM nexus.auth_passkey_flow f WHERE {row} AND expires_at>now(); COMMIT;")
    result = subprocess.run([*docker, "exec", "-i", fixture.container, "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
                             "-U", "postgres", "-d", "nx_" + project_id], input=statement,
                            capture_output=True, text=True, timeout=12)
    if result.returncode != 0:
        raise RuntimeError("Could not inspect or expire the disposable project's selected WebAuthn flow")
    if expire:
        verify(result.stdout.strip() == "1", "Expiry simulation did not update exactly one live flow")
        return None
    count, _, fingerprint = result.stdout.strip().partition("|")
    if (count, fingerprint) == ("0", ""):
        return 0, ""
    verify(count == "1" and re.fullmatch("[0-9a-f]{64}", fingerprint), "Unexpected WebAuthn flow probe result")
    return 1, fingerprint


def run(core):
    started = datetime.now(timezone.utc).isoformat()
    with private_database_core(core) as fixture, ExitStack() as stack:
        def project(name):
            p = Project(fixture.base, fixture.admin, name)
            for api in (p.editor, p.deploy):
                stack.callback(api.close)
            return p

        source, occupied, target = [project(name) for name in ("import-source", "import-with-flow", "import-fresh")]
        directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="nexus-import-mailbox-"))
        occupied_id = occupied.path.rsplit("/", 1)[1]
        peer_base, peer = fixture.start_passkey_replica([occupied_id], "https://localhost:9443", Path(directory))

        def editor(p):
            return stack.enter_context(closing(Api(peer_base, p.editor.token)))

        source_peer, occupied_peer, target_peer = [editor(p) for p in (source, occupied, target)]
        spec = {"resources": [
            {"name": "groups", "fields": [{"name": "title", "type": "text", "required": True}]},
            {"name": "tickets", "fields": [{"name": "group_id", "type": "uuid", "required": True, "references": "groups"},
                                          {"name": "amount", "type": "decimal", "required": True}]},
        ]}
        source.provision(spec)
        group = source.editor.call("POST", source.data("groups"), {"title": "original group"})
        ticket = source.editor.call("POST", source.data("tickets"), {"group_id": group["id"], "amount": "91.25"})
        data = b"NexusCore portable attachment\n\x00\xff\n"
        name = "import-sample.bin"
        code, _, raw = file_request(local_address(fixture.base), source.editor.token, "POST",
                                    source.path + "/files?name=" + name, data)
        verify(code == 200, "Failed to upload portable attachment")
        file_id = json.loads(raw)["id"]
        source.editor.call("POST", source.path + "/freeze", {})
        source_state = source.editor.call("GET", source.path + "/schema")
        source_history = source.editor.call("GET", source.path + "/versions")
        bundle = source.editor.call("GET", source.path + "/export")
        verify(source_state["mode"] == "production" and bundle["format"] == "nexuscore.project.v1" and
               len(bundle["files"]) == 1 and set(bundle["records"]) == {"groups", "tickets"},
               "Invalid source archive, schema or attachment count")
        initial = occupied.editor.call("GET", occupied.path + "/schema")
        empty = occupied.editor.call("GET", occupied.path + "/export")
        initial_history = occupied.editor.call("GET", occupied.path + "/versions")
        verify(initial["version"] == 0 and initial["mode"] == "development" and not initial["spec"]["resources"] and
               not empty["records"] and not empty["files"], "Challenge target must initially be empty")

        with closing(Api(peer_base)) as guest:
            discovery = guest.call("GET", occupied.path + "/auth/providers")
            verify(discovery["passkeys"], "Passkeys are not configured on the isolated replica")
            flow = guest.call("POST", occupied.path + "/auth/passkey_login_start", {})
        verify(flow.get("challenge") and flow["options"]["publicKey"].get("challenge"),
               "Anonymous WebAuthn login did not return a handle and browser challenge")
        docker = local_docker()
        before = flow_probe(docker, fixture, occupied_id, flow["challenge"])
        verify(before[0] == 1, "Anonymous challenge was not recorded before the import")
        denied_status, raw = occupied.editor.raw("POST", occupied.path + "/import", bundle)
        details = json.loads(raw).get("error", {})
        observed_state = occupied_peer.call("GET", occupied.path + "/schema")
        verify(denied_status == 409 and details.get("code") == "target_not_empty",
               f"Import with an active anonymous WebAuthn challenge returned HTTP {denied_status}, "
               f"installed version {observed_state['version']}; expected 409 target_not_empty and version 0")
        verify(observed_state == initial and occupied_peer.call("GET", occupied.path + "/versions") == initial_history and
               occupied_peer.call("GET", occupied.path + "/files") == [] and
               occupied_peer.call("GET", occupied.path + "/export") == empty,
               "Rejected import changed the previously empty target")
        after = flow_probe(docker, fixture, occupied_id, flow["challenge"])
        verify(after == before, "Rejected import removed or changed the active anonymous ceremony")
        flow_probe(docker, fixture, occupied_id, flow["challenge"], expire=True)
        verify(flow_probe(docker, fixture, occupied_id, flow["challenge"])[0] == 0,
               "Fixture's selected ceremony still appears active after expiry simulation")
        expired = occupied_peer.call("POST", occupied.path + "/import", bundle)
        expected = {"version": 1, "digest": source_state["digest"], "rows": 2, "files": 1}
        verify(expired == expected and occupied_peer.call("GET", occupied.path + "/export") == bundle,
               "Expired ceremony prevented an ordinary import into the otherwise unused target")

        fresh = target_peer.call("GET", target.path + "/export")
        verify(fresh == empty and target_peer.call("GET", target.path + "/schema")["version"] == 0,
               "Lost-response scenario must start with an independent, empty project")
        start = time.monotonic()
        committed = drop_committed_response(fixture.base, target.editor.token, target.path + "/import", bundle)
        forward_ms = round(1000 * (time.monotonic() - start), 3)
        verify(committed == expected, "Forwarder did not observe the expected committed import")
        killed_at = time.monotonic()
        fixture.process.kill()
        verify(fixture.process.wait(timeout=5) == -signal.SIGKILL, "Submitting core did not stop on SIGKILL")
        state = target_peer.call("GET", target.path + "/schema")
        verify((state["mode"], state["version"], state["digest"], state["spec"]) ==
               ("development", expected["version"], source_state["digest"], source_state["spec"]),
               "Surviving core disagrees with the committed portable schema")
        verify(target_peer.call("GET", target.data("groups")) == [group] and
               target_peer.call("GET", target.data("tickets")) == [ticket], "Imported UUIDs, native decimal or reference changed")
        files = target_peer.call("GET", target.path + "/files")
        verify(len(files) == 1 and (files[0]["id"], files[0]["size"], files[0]["name"]) == (file_id, len(data), name),
               "Imported attachment metadata changed")
        status, _, downloaded = file_request(local_address(peer_base), target.editor.token, "GET", target.path + "/files/" + file_id)
        verify(status == 200 and downloaded == data, "Imported attachment bytes differ")
        verified_ms = round(1000 * (time.monotonic() - killed_at), 3)
        repeat_status, reply = target_peer.raw("POST", target.path + "/import", bundle)
        verify(repeat_status == 409 and json.loads(reply)["error"]["code"] == "target_not_empty",
               "Repeated import should return target_not_empty after the lost success response")
        audit = target_peer.call("GET", target.path + "/audit")
        imports = sum(a["event"] == "project.imported" for a in audit)
        verify(imports == 1 and target_peer.call("GET", target.path + "/schema") == state and
               target_peer.call("GET", target.path + "/export") == bundle, "Redelivery modified committed state")
        verify(source_peer.call("GET", source.path + "/schema") == source_state and
               source_peer.call("GET", source.path + "/versions") == source_history and
               source_peer.call("GET", source.path + "/export") == bundle, "Source project changed during transfer")
        source_peer.call("GET", target.path + "/export", expect=(403,))
        with closing(Api(peer_base)) as health:
            verify(peer.poll() is None and health.call("GET", "/healthz") == {"status": "ok"},
                   "Surviving core failed readiness")
        return fixture.serialize_report({
            "started_utc": started, "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
            "portable_format": bundle["format"], "project_count": 3,
            "pending_passkey": {"active_exact_row_before": before[0], "import_status": denied_status,
                "error_code": details["code"], "same_active_row_after": after == before,
                "target_version_after_rejection": observed_state["version"], "empty_export_unchanged": True},
            "expired_passkey": {"expiry_simulation": "Only the selected disposable flow expiry was moved into the past with SQL.",
                "import_rows": expired["rows"], "import_files": expired["files"], "installed_version": expired["version"]},
            "interrupted_delivery": {"separate_target_initial_version": 0, "successful_upstream_result": committed,
                "downstream_response_lost": True, "commit_and_drop_ms": forward_ms, "issuer_exit_signal": "SIGKILL",
                "kill_to_verified_schema_rows_and_file_ms": verified_ms, "surviving_version": state["version"],
                "repeat_http": repeat_status, "repeat_error_code": "target_not_empty", "import_audit_events": imports},
            "recovered_attachment_bytes": len(downloaded), "recovered_attachment_sha256": hashlib.sha256(downloaded).hexdigest(),
            "source_archive_and_history_unchanged": True, "foreign_editor_export_http": 403, "final_readiness": "ok",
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
