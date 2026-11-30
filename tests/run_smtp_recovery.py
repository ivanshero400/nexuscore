#!/usr/bin/env python3
"""Exercise SMTP acknowledgment and native API interruption using two frozen projects."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import hashlib
import http.client
import json
from pathlib import Path
import signal
import threading
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from local_client import Api, Project
from restart import stop
from run_database_recovery import executable, interrupt, private_database_core
from smtp_recovery_relay import local_smtp_relay


FRONTEND = "https://127.0.0.1/auth/complete"
RECIPIENT = "private-fixture@example.test"


def request(base, route, method, body=None, bearer=None):
    # Open a separate connection for each local request, including overlapping requests.
    with closing(Api(base, bearer)) as client:
        status, raw = client.raw(method, route, body)
    return status, json.loads(raw)


def expect(response, status, phase, code=None):
    received, body = response
    error = body.get("error")
    actual_code = error.get("code") if isinstance(error, dict) else None
    if received != status or actual_code != code:
        safe_code = actual_code if actual_code in ("invalid_credentials", "mail_unavailable", "identity_unavailable") else None
        raise AssertionError(f"{phase}: received HTTP {received} {safe_code or ''}; expected HTTP {status} {code or ''}")
    return body


def delivered_token(mail, project):
    target = urlsplit(mail.link)
    fields = parse_qs(target.fragment, strict_parsing=True)
    if (target._replace(fragment="").geturl() != FRONTEND or mail.recipient != RECIPIENT or
            mail.project != project or mail.purpose != "magic" or not mail.token or
            fields != {"project": [project], "purpose": ["magic"], "token": [mail.token]}):
        raise AssertionError("Expected the operator's frontend with the tenant and magic challenge in its fragment")
    return mail.token


def run(core, provision_core):
    started = datetime.now(timezone.utc).isoformat()
    with private_database_core(core, provision_core=provision_core) as fixture, local_smtp_relay() as relay, ExitStack() as cleanup:
        projects = []
        for label in ("smtp-primary", "smtp-neighbour"):
            project = Project(fixture.base, fixture.admin, label)
            projects.append(project)
            for client in (project.editor, project.deploy):
                cleanup.callback(client.close)
            project.editor.call("POST", project.path + "/freeze", {})
            if project.editor.call("GET", project.path + "/schema")["mode"] != "production":
                raise AssertionError("Expected a frozen project")
        settings = relay.core_env
        ids = [p.path.rsplit("/", 1)[1] for p in projects]
        paths = [p.path + "/auth/" for p in projects]

        def issue(base, index):
            return request(base, paths[index] + "magic", "POST", {"email": RECIPIENT})

        def verify(base, index, token):
            return request(base, paths[index] + "verify", "POST", {"token": token})

        def accepted(response, phase):
            if expect(response, 200, phase) != {"accepted": True}:
                raise AssertionError("Mail start must acknowledge without returning the challenge")

        def me(base, index, session, phase):
            profile = expect(request(base, paths[index] + "me", "GET", bearer=session["access_token"]), 200, phase)
            if profile != session["user"] or profile["email"] != RECIPIENT:
                raise AssertionError("Authenticated profile changed")

        def still_valid(phase):
            for index, baseline in enumerate(sessions):
                me(survivor, index, baseline, phase)

        def distinct(mail):
            token = delivered_token(mail, ids[0])
            if token in all_tokens:
                raise AssertionError("Relay received a reused challenge")
            all_tokens.add(token)
            return token

        upgrade = {}
        if provision_core:
            # Reopen the frozen projects on the previous release to record its migration
            # checkpoint, then deliver a link before starting any upgraded process.
            previous, previous_process = fixture.start_smtp_replica(settings, provision_core)
            accepted(issue(previous, 0), "pre-upgrade issue")
            prior_link = delivered_token(relay.latest(RECIPIENT, "magic"), ids[0])
            stop(previous_process)
        sender, sender_process = fixture.start_smtp_replica(settings, core)
        survivor, survivor_process = fixture.start_smtp_replica(settings, core)
        if provision_core:
            restored = verify(survivor, 0, prior_link)
            profile = expect(restored, 200, "pre-upgrade link after migration")
            me(survivor, 0, profile, "pre-upgrade link session")
            expect(verify(survivor, 0, prior_link), 401, "pre-upgrade link replay", "invalid_credentials")
            upgrade["previous_link_after_upgrade_http"] = restored[0]
        initial = relay.counts()
        sessions = []
        all_tokens = set()
        for i in range(2):
            providers = expect(request(sender, paths[i] + "providers", "GET"), 200, "mail discovery")
            if providers.get("email_delivery") != "smtp":
                raise AssertionError("Identity API did not discover SMTP")
            accepted(issue(sender, i), "initial magic request")
            token = delivered_token(relay.latest(RECIPIENT, "magic"), ids[i])
            if token in all_tokens:
                raise AssertionError("Expected a distinct challenge per tenant")
            all_tokens.add(token)
            expect(verify(survivor, 1 - i, token), 401, "foreign tenant challenge", "invalid_credentials")
            session = expect(verify(survivor, i, token), 200, "initial login")
            UUID(session["user"]["id"])
            sessions.append(session)
            me(sender, i, session, "initial session")
            expect(request(survivor, paths[1 - i] + "me", "GET", bearer=session["access_token"]),
                   401, "foreign tenant session", "invalid_credentials")
        if sessions[0]["user"]["id"] == sessions[1]["user"]["id"]:
            raise AssertionError("Same email must have independent project accounts")

        with ThreadPoolExecutor(max_workers=2) as workers:
            # Leave the relay's final SMTP DATA response pending, then kill only the core
            # that submitted it. The other process and both databases remain available.
            relay.hold_next()
            interrupted = workers.submit(issue, sender, 0)
            held_mail = relay.wait_held(timeout=5)
            try:
                lost_token = distinct(held_mail)
                if interrupted.done():
                    raise AssertionError("Issuance finished before the SMTP DATA response")
                sender_process.kill()
                if sender_process.wait(timeout=5) != -signal.SIGKILL:
                    raise AssertionError("Fixture sender did not terminate on SIGKILL")
                try:
                    interrupted.result(timeout=4)
                except (http.client.RemoteDisconnected, ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                    pass
                else:
                    raise AssertionError("Interrupted sender unexpectedly returned an HTTP response")
                expect(verify(survivor, 0, lost_token), 401, "unacknowledged link after sender SIGKILL", "invalid_credentials")
            finally:
                relay.release_held(accept=False)
            still_valid("established session after sender crash")
            # The provisioning binary may be a prior release. Start the current
            # verification binary separately, with shared storage and no SMTP sender.
            verifier, verifier_process = fixture.start_replica()

            # On the live sender, an early verify attempt must neither authenticate nor
            # consume the token that will become active after successful delivery.
            relay.hold_next()
            inflight = workers.submit(issue, survivor, 0)
            held_mail = relay.wait_held(timeout=5)
            try:
                pending_token = distinct(held_mail)
                if inflight.done():
                    raise AssertionError("Live API accepted while SMTP acknowledgment was pending")
                if provision_core:
                    older_read = verify(fixture.base, 0, pending_token)
                    expect(older_read, 401, "previous replica checks pending link", "invalid_credentials")
                    upgrade["pending_link_on_previous_replica_http"] = older_read[0]
                expect(verify(verifier, 0, pending_token), 401, "unacknowledged link on live sender", "invalid_credentials")
                if inflight.done():
                    raise AssertionError("Live mail request ended before relay release")
            finally:
                relay.release_held(accept=True)
            accepted(inflight.result(timeout=5), "request after positive SMTP acknowledgment")

            # Race two independent core processes for the acknowledged token.
            gate = threading.Barrier(2, timeout=4)

            def exchange_once(base):
                gate.wait()
                return verify(base, 0, pending_token)

            winner1 = workers.submit(exchange_once, survivor)
            winner2 = workers.submit(exchange_once, verifier)
            responses = sorted([winner1.result(timeout=7), winner2.result(timeout=7)], key=lambda r: r[0])
            renewed = expect(responses[0], 200, "confirmed challenge exchange")
            expect(responses[1], 401, "second concurrent challenge exchange", "invalid_credentials")
            if renewed["user"] != sessions[0]["user"] or renewed["access_token"] in (s["access_token"] for s in sessions):
                raise AssertionError("Fresh challenge did not issue a distinct session for the original account")

        relay.reject_next()
        refusal = issue(survivor, 0)
        expect(refusal, 503, "SMTP DATA 451", "mail_unavailable")
        rejected_token = distinct(relay.latest(RECIPIENT, "magic"))
        expect(verify(verifier, 0, rejected_token), 401, "rejected delivery token", "invalid_credentials")
        still_valid("existing session after SMTP refusal")
        accepted(issue(survivor, 0), "fresh magic request after temporary SMTP rejection")
        recovered_token = distinct(relay.latest(RECIPIENT, "magic"))
        expect(verify(survivor, 1, recovered_token), 401, "recovery token in foreign project", "invalid_credentials")
        recovered = expect(verify(verifier, 0, recovered_token), 200, "recovery login")
        if (recovered["user"] != sessions[0]["user"] or
                recovered["access_token"] in {renewed["access_token"], *(s["access_token"] for s in sessions)}):
            raise AssertionError("Recovered login did not create a new session for the original project account")
        expect(verify(survivor, 0, recovered_token), 401, "recovery token replay", "invalid_credentials")
        expect(verify(survivor, 0, lost_token), 401, "abandoned delivery after recovery", "invalid_credentials")
        me(survivor, 0, recovered, "recovered session")
        still_valid("established sessions after recovery")
        for base, process in ((verifier, verifier_process), (survivor, survivor_process)):
            if process.poll() is not None or expect(request(base, "/healthz", "GET"), 200, "final health") != {"status": "ok"}:
                raise AssertionError("An unaffected core failed its final health check")

        counts = relay.counts()
        delta = {key: counts[key] - initial[key] for key in initial}
        expected_counts = {"data_received": 6, "accepted": 4, "rejected": 2, "held": 2, "released": 2}
        if any(delta[key] != n for key, n in expected_counts.items()) or delta["authenticated"] != 6:
            raise AssertionError(f"Unexpected relay counters: {delta}")
        return fixture.serialize_report({
            "started_utc": started, "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
            "provision_core_sha256": hashlib.sha256(Path(provision_core or core).read_bytes()).hexdigest(),
            "frozen_projects": len(projects), "issuer_process_exit_signal": "SIGKILL",
            "upgrade": upgrade, "relay_counters": delta, "distinct_magic_links": len(all_tokens),
            "interrupted_sender_http_response_received": False, "link_after_sender_exit_http": 401,
            "unacknowledged_live_link_http": 401, "live_sender_http_after_ack": 200,
            "concurrent_verification_after_ack_http": [r[0] for r in responses],
            "temporary_relay_refusal": {"smtp_status": 451, "core_http": refusal[0], "code": "mail_unavailable",
                                        "refused_link_http": 401},
            "retry": {"fresh_link_verified": True, "same_project_user_preserved": True, "replay_http": 401},
            "same_email_distinct_project_users": True, "cross_project_link_and_session_http": 401,
            "preexisting_sessions_verified_after_recovery": len(sessions), "healthy_current_core_processes": 2,
        })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--provision-core", type=executable, help="Provision projects with an earlier core before exercising the current binary")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = run(args.core, args.provision_core)
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
