#!/usr/bin/env python3
"""Exercise OIDC signing-key rollover, provider outage and recovery on two frozen tenants."""

import argparse
import base64
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import hashlib
import http.client
import ipaddress
import json
from pathlib import Path
import signal
import ssl
import time
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from local_client import Api, Project
from oidc_provider import local_oidc_provider
from run_database_recovery import executable, interrupt, private_database_core


SCHEMA = {"resources": [{"name": "notes", "owner_field": "owner", "fields": [
    {"name": "owner", "type": "uuid", "required": True, "private": True},
    {"name": "label", "type": "text", "required": True}]}]}


def check_provider_tls(provider):
    url = urlsplit(provider.issuer)
    if url.scheme != "https" or not ipaddress.ip_address(url.hostname).is_loopback:
        raise AssertionError("Expected a loopback HTTPS issuer")
    # No credentials or authorization parameters are sent in either TLS handshake.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with closing(http.client.HTTPSConnection(url.hostname, url.port, timeout=5, context=context)) as conn:
        try:
            conn.connect()
        except ssl.SSLCertVerificationError:
            pass
        else:
            raise AssertionError("Issuer TLS accepted without its private CA")
    context.load_verify_locations(cafile=provider.ca_file)
    with closing(http.client.HTTPSConnection(url.hostname, url.port, timeout=5, context=context)) as conn:
        conn.connect()
        fingerprint = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
    return {"empty_trust_rejected": True, "hostname_verified_with_fixture_ca": True,
            "leaf_der_sha256": fingerprint}


def start_flow(guest, path, provider, client_index):
    start = guest.call("POST", path + "oauth_start", {"provider": "oidc"})
    auth_url = urlsplit(start["authorization_url"])
    origin = urlsplit(provider.issuer)
    if (auth_url.scheme, auth_url.netloc) != (origin.scheme, origin.netloc):
        raise AssertionError("Authorization URL did not point to the disposable issuer")
    query = parse_qs(auth_url.query)
    client = provider.clients[client_index]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(start["binding"].encode()).digest()).rstrip(b"=").decode()
    expected = {"response_type": "code", "client_id": client.client_id, "redirect_uri": client.redirect_uri,
                "state": start["state"], "code_challenge": challenge, "code_challenge_method": "S256"}
    if (any(query.get(key) != [value] for key, value in expected.items()) or not query.get("nonce") or
            "openid" not in query.get("scope", [""])[0].split() or start["binding"] in start["authorization_url"]):
        raise AssertionError("Unexpected authorization code, state, callback or PKCE parameters")
    try:
        callback = provider.authorize(start["authorization_url"])
    except Exception as exc:
        # URLs in transport errors can contain a live authorization code or state.
        raise AssertionError(f"Local HTTPS authorization/callback failed ({type(exc).__name__})") from None
    if callback.get("state") != start["state"] or not callback.get("code"):
        raise AssertionError("Registered callback did not receive the expected state and code")
    return {"state": callback["state"], "binding": start["binding"], "code": callback["code"], "provider": "oidc"}


def safe_error(client, method, endpoint, payload=None):
    status, content = client.raw(method, endpoint, payload)
    try:
        code = json.loads(content)["error"]["code"]
    except (ValueError, TypeError, KeyError):
        code = "unknown"
    if code not in ("invalid_credentials", "identity_unavailable"):
        code = "unknown"
    return status, code


def assert_denied(client, method, endpoint, phase, payload=None):
    result = safe_error(client, method, endpoint, payload)
    if result != (401, "invalid_credentials"):
        raise AssertionError(f"{phase}: expected 401 invalid_credentials, received {result}")
    return result[0]


def consumed(guest, path, flow, provider, phase):
    before = provider.counts().copy()
    status = assert_denied(guest, "POST", path + "oauth_finish", phase, flow)
    if provider.counts() != before:
        raise AssertionError(f"{phase}: rejected state reached the provider")
    return {"http_status": status, "provider_calls": 0}


def provider_failure(guest, path, provider, mode, expected_status, expected_code):
    flow = start_flow(guest, path, provider, 0)
    provider.set_token_mode(mode)
    before = provider.counts().copy()
    start = time.monotonic()
    status, code = safe_error(guest, "POST", path + "oauth_finish", flow)
    elapsed_ms = round((time.monotonic() - start) * 1000, 3)
    after = provider.counts()
    attempts = after["token_requests"] - before["token_requests"]
    failures = after["token_" + mode] - before["token_" + mode]
    if ((status, code) != (expected_status, expected_code) or
            attempts != 1 or failures != 1 or after["token_success"] != before["token_success"]):
        raise AssertionError(f"Token endpoint {mode}: core returned HTTP {status} {code}; "
                             f"provider observed {attempts} exchange attempt(s), {failures} {mode} response(s); "
                             f"expected HTTP {expected_status} {expected_code} and one exchange attempt")
    return flow, {"http_status": status, "error_code": code, "token_endpoint_requests": attempts,
                  "classified_provider_responses": failures, "finish_elapsed_ms": elapsed_ms}


def run(core):
    started = datetime.now(timezone.utc).isoformat()
    with private_database_core(core) as fixture, local_oidc_provider() as provider, ExitStack() as stack:
        projects = [Project(fixture.base, fixture.admin, label) for label in ("oidc-primary", "oidc-neighbour")]
        for project in projects:
            for client in (project.editor, project.deploy):
                stack.callback(client.close)
            project.provision(SCHEMA)
            project.editor.call("POST", project.path + "/freeze", {})
            if project.editor.call("GET", project.path + "/schema")["mode"] != "production":
                raise AssertionError("Expected a frozen identity-test project")
        ids = [p.path.rsplit("/", 1)[1] for p in projects]
        paths = [p.path + "/auth/" for p in projects]
        tls = check_provider_tls(provider)
        base, replica = fixture.start_oidc_replica(provider.core_env(*ids))
        guest = stack.enter_context(closing(Api(base)))
        for path in paths:
            if "oidc" not in guest.call("GET", path + "providers")["oauth"]:
                raise AssertionError("Configured OIDC issuer is missing from project discovery")

        def finish(index, flow):
            session = guest.call("POST", paths[index] + "oauth_finish", flow)
            user_id = str(UUID(session["user"]["id"]))
            client = stack.enter_context(closing(Api(base, session["access_token"])))
            if client.call("GET", paths[index] + "me")["id"] != user_id:
                raise AssertionError("Authenticated profile disagrees with the session subject")
            return client, user_id

        def login(index):
            return finish(index, start_flow(guest, paths[index], provider, index))

        first = start_flow(guest, paths[0], provider, 0)
        wrong_project = consumed(guest, paths[1], first, provider, "cross-project OAuth state")
        a, uid_a = finish(0, first)
        replay = consumed(guest, paths[0], first, provider, "successful state replay")
        b, uid_b = login(1)
        if uid_a == uid_b:
            raise AssertionError("Same provider subject generated the same local account in both projects")
        for client, other in ((a, 1), (b, 0)):
            assert_denied(client, "GET", paths[other] + "me", "cross-project session")
        note_ids = [client.call("POST", project.data("notes"), {"label": label})["id"]
                    for client, project, label in zip((a, b), projects, ("first", "second"))]
        old = provider.counts().copy()
        if (old["signed_key_1"] != 2 or old["signed_key_2"] != 0 or
                old["jwks_key_1"] < 1 or old["token_success"] != 2):
            raise AssertionError("Initial sessions lacked matching first-key signing and JWKS evidence")

        provider.rotate()
        rolled, uid_rolled = login(0)
        updated = provider.counts().copy()
        if (uid_rolled != uid_a or updated["signed_key_2"] != old["signed_key_2"] + 1 or
                updated["jwks_key_2"] <= old["jwks_key_2"] or rolled.token == a.token):
            raise AssertionError("Rollover did not establish a fresh session with the new issuer key")
        failed, outage = provider_failure(guest, paths[0], provider, "unavailable", 503, "identity_unavailable")
        before_reads = provider.counts().copy()
        for index, (client, identifier) in enumerate(((a, uid_a), (b, uid_b))):
            if client.call("GET", paths[index] + "me")["id"] != identifier:
                raise AssertionError("Pre-existing session failed during the token endpoint outage")
            row = client.call("GET", projects[index].data("notes", note_ids[index]))
            if row["id"] != note_ids[index] or "owner" in row:
                raise AssertionError("Owner-scoped record unavailable during provider outage")
        if provider.counts() != before_reads:
            raise AssertionError("Existing sessions contacted the provider during the outage")
        provider.set_token_mode("normal")
        failed_replay = consumed(guest, paths[0], failed, provider, "outage state replay after recovery")
        invalid_flow, invalid = provider_failure(guest, paths[0], provider, "invalid_grant", 401, "invalid_credentials")
        provider.set_token_mode("normal")
        invalid_replay = consumed(guest, paths[0], invalid_flow, provider, "invalid-grant state replay")
        recovered_a, restored_a = login(0)
        recovered_b, restored_b = login(1)
        if ((restored_a, restored_b) != (uid_a, uid_b) or
                len({a.token, b.token, rolled.token, recovered_a.token, recovered_b.token}) != 5):
            raise AssertionError("Fresh sign-ins did not preserve tenant accounts and issue distinct sessions")
        if a.call("POST", paths[0] + "logout", {}) != {"revoked": True}:
            raise AssertionError("Logout did not confirm session revocation")
        logout_status = assert_denied(a, "GET", paths[0] + "me", "revoked session")
        for client, index, expected in ((rolled, 0, uid_a), (recovered_a, 0, uid_a), (b, 1, uid_b), (recovered_b, 1, uid_b)):
            if client.call("GET", paths[index] + "me")["id"] != expected:
                raise AssertionError("Logging out one session affected another session")
        if guest.call("GET", "/healthz") != {"status": "ok"} or replica.poll() is not None:
            raise AssertionError("Configured core replica was unavailable after recovery")
        counts = provider.counts().copy()
        if (counts["authorize"] != 7 or counts["callback"] != 7 or counts["token_requests"] != 7 or
                counts["token_success"] != 5 or counts["signed_key_1"] != 2 or counts["signed_key_2"] != 3):
            raise AssertionError("Unexpected provider call counts across the seven authorization flows")
        return fixture.serialize_report({
            "started_utc": started, "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
            "project_count": 2, "project_mode": "production", "issuer_transport": tls,
            "same_provider_subject_distinct_local_users": uid_a != uid_b,
            "cross_project_session_http_status": [401, 401], "cross_project_state": wrong_project,
            "successful_state_replay": replay, "rollover": {"first_key_verified_logins": old["signed_key_1"],
                "new_key_fetched": updated["jwks_key_2"] > old["jwks_key_2"], "same_account": uid_a == uid_rolled},
            "token_endpoint_outage": outage, "existing_sessions_during_outage": {
                "profiles_read": 2, "owner_scoped_records_read": 2, "provider_calls": 0},
            "outage_state_replay_after_provider_recovery": failed_replay,
            "provider_invalid_grant": invalid, "invalid_grant_state_replay": invalid_replay,
            "new_sessions_after_recovery_preserved_both_accounts": True,
            "logout": {"revoked_session_me_http_status": logout_status, "other_sessions_verified": 4},
            "provider_counts": counts, "final_health": "ok",
        })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = run(args.core)
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
