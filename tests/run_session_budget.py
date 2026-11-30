#!/usr/bin/env python3
"""Measure session reads, project rate limits and logout with two verified accounts on one loopback IP."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import secrets
import signal
from tempfile import TemporaryDirectory
import time

from local_client import Api, Project
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core


def account(base, project, mailbox, name):
    credentials = {"email": f"{name}-{secrets.token_hex(6)}@example.test", "password": secrets.token_urlsafe(24)}
    prefix = project.path + "/auth/"
    with closing(Api(base)) as public:
        accepted = public.call("POST", prefix + "register", credentials)
        verify(accepted == {"accepted": True}, "Registration was not acknowledged")
        messages = [json.loads(f.read_bytes()) for f in mailbox.glob("identity-*.json")]
        matches = [m for m in messages if (m["to"], m["project"], m["purpose"]) ==
                   (credentials["email"], project.path.split("/")[-1], "register")]
        verify(len(matches) == 1, "Expected exactly one new registration email in the private mailbox")
        first = public.call("POST", prefix + "verify", {"token": matches[0]["token"], "password": credentials["password"]})
        second = public.call("POST", prefix + "login", credentials)
    verify(first["user"] == second["user"] and first["access_token"] != second["access_token"],
           "Expected independent sessions for the same verified password user")
    with closing(Api(base, first["access_token"])) as owner:
        row = owner.call("POST", project.data("notes"), {"text": name})
    return {"path": project.path, "auth": prefix, "password_login": credentials, "user": first["user"],
            "main": first["access_token"], "untouched": second["access_token"], "row": row,
            "row_path": project.data("notes", row["id"])}


def run(core, baseline):
    started = datetime.now(timezone.utc).isoformat()
    with private_database_core(core) as fixture, TemporaryDirectory(prefix="nexus-session-mail-") as tmp:
        mailbox = Path(tmp)
        projects = []
        schema = {"resources": [{"name": "notes", "owner_field": "owner", "fields": [
            {"name": "owner", "type": "uuid", "required": True, "private": True},
            {"name": "text", "type": "text", "required": True}]}]}
        for label in ("session-volume", "session-neighbour"):
            p = Project(fixture.base, fixture.admin, label)
            with closing(p.editor), closing(p.deploy):
                p.provision(schema)
                verify(p.editor.call("POST", p.path + "/freeze", {})["mode"] == "production", "Freeze failed")
            projects.append(p)
        setup, _ = fixture.start_passkey_replica([p.path.split("/")[-1] for p in projects], "https://localhost:9443", mailbox)
        a, b = [account(setup, p, mailbox, label) for p, label in zip(projects, ("a", "b"))]
        verify(a["user"]["id"] != b["user"]["id"], "Tenant fixture identities must be independent")
        base = fixture.base

        def observe(tenant, action, session="main"):
            token = tenant[session] if session else None
            if action == "row":
                method, path, payload = "GET", tenant["row_path"], None
            else:
                method, path = ("GET" if action == "me" else "POST"), tenant["auth"] + action
                payload = tenant["password_login"] if action == "login" else {} if action == "logout" else None
            # Use a fresh connection for each observation, including after the minute-long idle window.
            with closing(Api(base, token)) as client:
                status, raw, headers = client.raw_with_headers(method, path, payload)
            value = json.loads(raw)
            result = {"http": status}
            if status == 200:
                if action == "login":
                    valid = value.get("user") == tenant["user"] and bool(value.get("access_token"))
                else:
                    valid = value == {"row": tenant["row"], "me": tenant["user"], "logout": {"revoked": True}}[action]
                verify(valid, f"Unexpected successful {action} response for this account")
            else:
                code = value.get("error", {}).get("code")
                verify((status, code) in {(401, "invalid_credentials"), (429, "rate_limited"), (429, "auth_rate_limited")},
                       f"Unexpected {action} status {status}")
                result["code"] = code
            if headers.get("Retry-After") is not None:
                result["retry_after"] = headers["Retry-After"]
            return result

        def state(tenant):
            return {session: {action: observe(tenant, action, session) for action in ("row", "me")}
                    for session in ("main", "untouched")}

        def expected_views(sample):
            return all(sample[session][action]["http"] == expected
                       for session, expected in (("main", 401), ("untouched", 200)) for action in ("row", "me"))

        traffic_start = time.monotonic()
        seen = Counter()
        for _ in range(72):
            r = observe(a, "me")
            seen[f"{r['http']} {r.get('code', '')}".rstrip()] += 1
        traffic_ms = round(1000 * (time.monotonic() - traffic_start), 3)
        verify(traffic_ms < 60000, "The 72-request observation crossed its one-minute measurement window")
        neighbour_login = observe(b, "login", None)
        neighbour_logout = observe(b, "logout")
        immediate = state(b)
        # Allow the actual fixed-window buckets on this same process to expire without clock or DB manipulation.
        idle_start = time.monotonic()
        time.sleep(61)
        idle_ms = round(1000 * (time.monotonic() - idle_start), 3)
        after_reset = state(b)
        after_reset_login = observe(b, "login", None)
        with closing(Api(base, fixture.admin)) as root:
            root.call("PATCH", a["path"], {"rate_limit_per_minute": 3})
            quota_reads = [observe(a, "me") for _ in range(4)]
            # Even a core which doesn't charge /auth/me must exhaust its budget on admitted row reads.
            quota_rows = [observe(a, "row") for _ in range(4)]
            verify(quota_rows[-1].get("code") == "rate_limited", "Small project quota was not reached by row reads")
            neighbour_during_quota = {action: observe(b, action, "untouched") for action in ("me", "row")}
            limited_logout = observe(a, "logout")
            limited_state = state(a)
            root.call("PATCH", a["path"], {"rate_limit_per_minute": 10000})
            restored = state(a)
        with closing(Api(base)) as public:
            verify(public.call("GET", "/healthz") == {"status":"ok"} and fixture.process.poll() is None,
                   "Measured core failed its final health check")

        checks = {
            "all_authenticated_reads_succeeded": seen == {"200": 72},
            "neighbour_password_signin_during_pressure": neighbour_login["http"] == 200,
            "neighbour_logout_during_pressure": neighbour_logout["http"] == 200,
            "immediate_neighbour_revocation_and_untouched_access": expected_views(immediate),
            "neighbour_revocation_persisted_through_window_reset": expected_views(after_reset),
            "password_login_after_window_reset": after_reset_login["http"] == 200,
            "configured_project_accepts_three_session_reads": [r["http"] for r in quota_reads] == [200, 200, 200, 429] and
                quota_reads[-1].get("code") == "rate_limited" and quota_reads[-1].get("retry_after") == "60",
            "session_reads_share_row_budget": all(r.get("code") == "rate_limited" for r in quota_rows),
            "other_tenant_unaffected_by_quota": all(r["http"] == 200 for r in neighbour_during_quota.values()),
            "logout_available_at_exhausted_project_budget": limited_logout["http"] == 200,
            "revoked_session_cannot_read_own_row_at_quota": limited_state["main"]["row"]["http"] == 401,
            "untouched_session_subject_to_quota": limited_state["untouched"]["me"].get("code") == "rate_limited" and
                limited_state["untouched"]["row"].get("code") == "rate_limited",
            "revocation_and_untouched_access_after_budget_lift": expected_views(restored),
        }
        if not baseline:
            verify(all(checks.values()), "Session budget regressions: " + ", ".join(k for k, ok in checks.items() if not ok))
        return fixture.serialize_report({
            "started_utc": started, "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
            "mode": "baseline" if baseline else "acceptance", "verified_password_accounts": 2, "frozen_projects": 2,
            "measurement": "One native API process and loopback source. Registration and session setup used a separate replica.",
            "a_identity_reads": {"attempts": 72, "status_counts": dict(seen), "elapsed_ms": traffic_ms},
            "b_password_login_under_pressure": neighbour_login, "b_logout_under_pressure": neighbour_logout,
            "b_immediate_session_access": immediate, "actual_idle_ms": idle_ms, "b_session_access_after_reset": after_reset,
            "b_fresh_password_login_after_reset": after_reset_login, "a_configured_budget_per_minute": 3,
            "a_identity_reads_on_fresh_budget": quota_reads, "a_owned_row_reads_on_same_budget": quota_rows,
            "b_while_a_at_quota": neighbour_during_quota, "a_logout_at_quota": limited_logout,
            "a_access_at_quota_after_logout": limited_state, "a_access_after_budget_lift": restored,
            "checks": checks, "health": "ok",
        })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--baseline", action="store_true", help="Record legacy behavior without requiring corrected limits")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args.core, args.baseline)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
