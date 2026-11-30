#!/usr/bin/env python3
"""Run WebAuthn enrollment-limit and replica recovery checks with real browser credentials."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import signal
import tempfile
import threading

from local_client import Api, Project
from restart import stop
from run_database_recovery import executable, interrupt, private_database_core


def error_code(body):
    detail = body.get("error")
    if not isinstance(detail, dict):
        return None
    code = detail.get("code")
    return code if code in ("invalid_credentials", "passkey_limit", "recent_login_required", "auth_rate_limited") else "other"


def expect(reply, status, phase, code=None):
    received, body = reply
    actual = error_code(body)
    if (received, actual) != (status, code):
        raise AssertionError(f"{phase}: received HTTP {received} {actual or ''}; expected {status} {code or ''}")
    return body


def run(core, chromium, previous=None):
    from passkey_browser import passkey_browser

    started = datetime.now(timezone.utc).isoformat()
    current_digest = hashlib.sha256(Path(core).read_bytes()).hexdigest()
    upgrade = {}
    with tempfile.TemporaryDirectory(prefix="nexus-passkeys-") as private, ExitStack() as cleanup:
        mailbox = Path(private) / "mail"
        mailbox.mkdir(mode=0o700)
        binary = Path(core)
        if previous:
            previous_digest = hashlib.sha256(Path(previous).read_bytes()).hexdigest()
            if previous_digest == current_digest:
                raise ValueError("The upgrade drill requires two distinct core builds")
            # Every replica uses this fixture-owned path. Switch it only after all old processes stop.
            binary = Path(private) / "nexus"
            binary.symlink_to(Path(previous).resolve())
        fixture = cleanup.enter_context(private_database_core(binary))
        browser = cleanup.enter_context(passkey_browser(chromium))
        projects = []
        for name in ("passkey-owner", "passkey-neighbour"):
            project = Project(fixture.base, fixture.admin, name)
            projects.append(project)
            for client in (project.editor, project.deploy):
                cleanup.callback(client.close)
            if previous and name == "passkey-owner":
                from run_restored_passwords import SCHEMA
                project.provision(SCHEMA)
            project.editor.call("POST", project.path + "/freeze", {})
            if project.editor.call("GET", project.path + "/schema")["mode"] != "production":
                raise AssertionError("The passkey drill requires frozen projects")
        ids = [p.path.rsplit("/", 1)[1] for p in projects]
        paths = [p.path + "/auth/" for p in projects]

        def replica():
            return fixture.start_passkey_replica(ids, browser.origin, mailbox)

        issuer, issuer_process = replica()
        peer, peer_process = replica()
        http_counts = Counter()
        counts_lock = threading.Lock()
        def http(base, tenant, action, body=None, bearer=None):
            method = "POST" if body is not None else "GET"
            with closing(Api(base, bearer)) as client:
                status, content = client.raw(method, paths[tenant] + action, body)
            with counts_lock:
                http_counts[status] += 1
            return status, json.loads(content)

        email = "passkeys@example.test"
        sessions = []
        for index in range(2):
            if not expect(http(issuer, index, "providers"), 200, "provider discovery").get("passkeys"):
                raise AssertionError("Expected a configured WebAuthn provider")
            accepted = expect(http(issuer, index, "magic", {"email": email}), 200, "bootstrap magic request")
            if accepted != {"accepted": True}:
                raise AssertionError("Unexpected bootstrap magic acknowledgment")
            messages = [json.loads(p.read_bytes()) for p in mailbox.glob("identity-*.json")]
            tokens = [m["token"] for m in messages if (m["to"], m["project"], m["purpose"]) == (email, ids[index], "magic")]
            if len(tokens) != 1:
                raise AssertionError("Expected one challenge in the fixture-owned private mailbox")
            session = expect(http(peer, index, "verify", {"token": tokens[0]}), 200, "bootstrap session")
            sessions.append(session)
        if sessions[0]["user"]["id"] == sessions[1]["user"]["id"]:
            raise AssertionError("Expected separate tenant accounts for the shared email")

        def inventory(base, tenant):
            result = expect(http(base, tenant, "passkeys", bearer=sessions[tenant]["access_token"]), 200, "list passkeys")
            items = result["credentials"]
            if len(items) != len(set(items)):
                raise AssertionError("Duplicate record in passkey inventory")
            return set(items)

        def prepare(base, tenant, known):
            flow = expect(http(base, tenant, "passkey_register_start", {}, sessions[tenant]["access_token"]),
                          200, "begin enrollment")
            public = flow["options"]["publicKey"]
            excludes = {entry["id"] for entry in public.get("excludeCredentials", [])}
            selection = public["authenticatorSelection"]
            if excludes != known or selection.get("userVerification") != "required" or selection.get("residentKey") != "required":
                raise AssertionError("Enrollment did not describe the expected exclusions and verification policy")
            device = browser.new_device()
            attestation = browser.create(device, flow["options"])
            if not attestation["response"].get("attestationObject") or attestation["id"] in known:
                raise AssertionError("Expected a fresh authenticator attestation")
            return device, {"challenge": flow["challenge"], "credential": attestation}

        def enroll(base, tenant, proof):
            return http(base, tenant, "passkey_register_finish", proof, sessions[tenant]["access_token"])

        def registered(reply):
            if expect(reply, 200, "complete registration") != {"registered": True}:
                raise AssertionError("Missing registration confirmation")

        def assertion(base, tenant, device, expected_id):
            flow = expect(http(base, tenant, "passkey_login_start", {}), 200, "begin discoverable login")
            credential = browser.get(device, flow["options"])
            if credential["id"] != expected_id or not credential["response"].get("signature"):
                raise AssertionError("Expected an assertion signed by the selected device")
            return {"challenge": flow["challenge"], "credential": credential}

        def signed_session(base, tenant, proof):
            result = expect(http(base, tenant, "passkey_login_finish", proof), 200, "finish signed login")
            if result["user"] != sessions[tenant]["user"] or result["access_token"] == sessions[tenant]["access_token"]:
                raise AssertionError("Signed login did not create a new session for the same tenant account")
            profile = expect(http(base, tenant, "me", bearer=result["access_token"]), 200, "signed session profile")
            if profile != sessions[tenant]["user"]:
                raise AssertionError("Signed session did not resolve to the expected account")
            return result

        known = inventory(issuer, 0)
        if known or inventory(peer, 1):
            raise AssertionError("Expected clean passkey inventories")
        devices = []
        for i in range(15):
            first, second = (issuer, peer) if i % 2 == 0 else (peer, issuer)
            device, proof = prepare(first, 0, known)
            registered(enroll(second, 0, proof))
            credential_id = proof["credential"]["id"]
            known.add(credential_id)
            devices.append((device, credential_id))
        if inventory(peer, 0) != known:
            raise AssertionError("Initial 15 registrations disagree with tenant inventory")

        if previous:
            device, credential_id = devices[0]
            original = signed_session(peer, 0, assertion(issuer, 0, device, credential_id))
            with closing(Api(issuer, original["access_token"])) as owner:
                receipt = owner.call("POST", projects[0].data("receipts"), {"title": "private-book"})
            record = projects[0].data("receipts", receipt["id"])
            for process in (issuer_process, peer_process, fixture.process):
                stop(process)
            binary.unlink()
            binary.symlink_to(Path(core).resolve())
            issuer, issuer_process = replica()
            peer, peer_process = replica()
            if inventory(issuer, 0) != known or inventory(peer, 1):
                raise AssertionError("In-place upgrade changed the registered credentials")
            renewed = signed_session(peer, 0, assertion(issuer, 0, device, credential_id))
            for session in (original, renewed):
                with closing(Api(peer, session["access_token"])) as owner:
                    if owner.call("GET", record) != receipt:
                        raise AssertionError("Passkey session did not retain its owner's receipt")
            with closing(Api(peer, sessions[1]["access_token"])) as neighbor:
                neighbor.call("GET", record, expect=(401,))
            upgrade = {"previous_core_sha256": previous_digest, "in_place_upgrade": {
                "credentials_preserved": len(known), "fresh_signed_login_verified": True,
                "old_and_new_sessions_read_original_receipt": True, "foreign_session_receipt_http": 401}}

        pending = [prepare(base, 0, known) for base in (issuer, peer)]
        if pending[0][1]["challenge"] == pending[1][1]["challenge"]:
            raise AssertionError("Expected two independent enrollment ceremonies")
        gate = threading.Barrier(2, timeout=5)
        def finish_at_limit(index):
            gate.wait()
            return enroll((peer, issuer)[index], 0, pending[index][1])

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(finish_at_limit, i) for i in range(2)]
            outcomes = [f.result(timeout=12) for f in futures]
        retained = inventory(peer, 0)
        summaries = sorted((reply[0], error_code(reply[1]) or "") for reply in outcomes)
        if summaries != [(200, ""), (409, "passkey_limit")] or len(retained) != 16:
            raise AssertionError(f"Two valid enrollment finishes at 15 credentials returned {summaries}; "
                                 f"retained {len(retained)}, expected HTTP 200 and HTTP 409 passkey_limit with 16 retained")
        winner = next(i for i, reply in enumerate(outcomes) if reply[0] == 200)
        loser = pending[1-winner][1]
        registered(outcomes[winner])
        known.add(pending[winner][1]["credential"]["id"])
        if known != retained or loser["credential"]["id"] in retained:
            raise AssertionError("Persisted inventory does not match the successful enrollment")
        at_cap = http(issuer, 0, "passkey_register_start", {}, sessions[0]["access_token"])
        expect(at_cap, 409, "new enrollment at cap", "passkey_limit")

        first_device, first_id = devices[0]
        login = assertion(issuer, 0, first_device, first_id)
        stop(issuer_process)
        if issuer_process.poll() is None:
            raise AssertionError("Login-issuing process did not stop")
        restarted, replacement_process = replica()
        if replacement_process.pid in (issuer_process.pid, peer_process.pid):
            raise AssertionError("Expected a newly started core process")
        post_restart = signed_session(restarted, 0, login)
        replay = http(peer, 0, "passkey_login_finish", login)
        expect(replay, 401, "signed login replay after restart", "invalid_credentials")

        b_device, registration_b = prepare(peer, 1, set())
        registered(enroll(restarted, 1, registration_b))
        b_id = registration_b["credential"]["id"]
        signed_session(peer, 1, assertion(restarted, 1, b_device, b_id))
        foreign = http(restarted, 1, "passkey_login_finish", assertion(peer, 1, first_device, first_id))
        expect(foreign, 401, "A authenticator used for B login", "invalid_credentials")
        expect(http(peer, 1, "me", bearer=post_restart["access_token"]), 401, "A session in B", "invalid_credentials")
        if inventory(restarted, 1) != {b_id}:
            raise AssertionError("B's authenticator inventory was affected by A")

        removed = expect(http(peer, 0, "passkey_remove", {"id": first_id}, sessions[0]["access_token"]), 200, "revoke passkey")
        known.remove(first_id)
        if removed != {"removed": True} or inventory(restarted, 0) != known:
            raise AssertionError("Removal did not free exactly one slot")
        stale = enroll(restarted, 0, loser)
        expect(stale, 401, "rejected enrollment replayed after a slot became free", "invalid_credentials")
        revoked = http(peer, 0, "passkey_login_finish", assertion(restarted, 0, first_device, first_id))
        expect(revoked, 401, "login with revoked authenticator", "invalid_credentials")
        new_device, fresh = prepare(peer, 0, known)
        registered(enroll(restarted, 0, fresh))
        new_id = fresh["credential"]["id"]
        known.add(new_id)
        signed_session(peer, 0, assertion(restarted, 0, new_device, new_id))
        if inventory(restarted, 0) != known or inventory(peer, 1) != {b_id}:
            raise AssertionError("Final credential inventories disagree with confirmed changes")

        for base, process in ((peer, peer_process), (restarted, replacement_process)):
            with closing(Api(base)) as client:
                if process.poll() is not None or client.call("GET", "/healthz") != {"status": "ok"}:
                    raise AssertionError("Core replica unavailable at end of passkey drill")
        return fixture.serialize_report({
            "started_utc": started, "core_sha256": current_digest, **upgrade,
            "chromium_version": browser.version, "origin": browser.origin, "frozen_projects": len(projects),
            "browser_counts": browser.counts(), "auth_http_status_counts": dict(sorted(http_counts.items())),
            "enrollment_boundary": {"existing": 15, "valid_enrollment_finishes_http": [s[0] for s in summaries],
                "rejection_code": summaries[1][1], "retained": len(retained), "start_at_cap_http": at_cap[0]},
            "login_across_restart": {"issuer_exited": True, "fresh_session_verified": True, "replay_http": replay[0]},
            "foreign_signed_assertion_http": foreign[0], "foreign_session_http": 401,
            "removal_and_replacement": {"freed_slots": 1, "rejected_finish_replay_http": stale[0],
                "revoked_credential_signed_login_http": revoked[0], "replacement_signed_login_verified": True},
            "final_credentials": {"a": len(known), "b": 1}, "healthy_api_replicas": 2,
        })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--chromium", required=True, type=executable)
    parser.add_argument("--previous-core", type=executable, help="Enroll with an earlier binary before upgrading the same DB")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = run(args.core, args.chromium, args.previous_core)
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
