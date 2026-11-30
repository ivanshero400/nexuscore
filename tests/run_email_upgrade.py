#!/usr/bin/env python3
"""Upgrade a private installation in place, preserving current account and receipt access."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import secrets
import signal

from local_client import Api
from recovery_trust import require
from restart import stop
from run_database_recovery import executable, interrupt, private_database_core
from run_restored_passwords import Bookstore, Buyer
from smtp_recovery_relay import local_smtp_relay


class LoopbackClient:
    """Use the same HTTP assertions as the private-container bookstore drill."""
    def __init__(self, base):
        self.base = base

    def call(self, method, path, key=None, data=None, expected=200):
        with closing(Api(self.base, key)) as client:
            return client.call(method, path, data, expect=(expected,))


def challenge(api, relay, shop, purpose, email, password=None):
    body = {"email": email}
    if password is not None:
        body["password"] = password
    accepted = api.call("POST", shop.path + "/auth/" + purpose, data=body)
    require(accepted == {"accepted": True}, "Expected public challenge acknowledgment")
    mail = relay.latest(email, purpose)
    require(mail.project == shop.id and mail.token, "Challenge was not delivered for the expected project")
    return mail.token


def register(api, relay, admin, label, email):
    shop = Bookstore.create(api, admin, "upgrade-" + label)
    password = secrets.token_urlsafe(24)
    token = challenge(api, relay, shop, "register", email, password)
    session = api.call("POST", shop.path + "/auth/verify", data={"token": token, "password": password})
    require(session["user"]["email"] == email, "Unexpected registered profile")
    receipt = api.call("POST", shop.path + "/data/receipts", session["access_token"], {"title": "book-" + label})
    return Buyer(shop, session["user"], password, session["access_token"], "", receipt)


def run(previous, core):
    previous_digest = hashlib.sha256(Path(previous).read_bytes()).hexdigest()
    candidate_digest = hashlib.sha256(Path(core).read_bytes()).hexdigest()
    require(previous_digest != candidate_digest, "Upgrade drill requires two distinct core builds")
    started = datetime.now(timezone.utc).isoformat()
    with private_database_core(core, provision_core=previous) as fixture, local_smtp_relay() as relay:
        old_base, old_process = fixture.start_smtp_replica(relay.core_env, previous)
        old = LoopbackClient(old_base)
        email = "upgrade@example.test"
        buyer, neighbor = [register(old, relay, fixture.admin, label, email) for label in ("primary", "neighbor")]
        require(buyer.profile["id"] != neighbor.profile["id"], "Independent tenants share a user ID")
        new_password = secrets.token_urlsafe(24)
        recovery = challenge(old, relay, buyer.shop, "recover", email)
        session = buyer.finish_reset(old, recovery, new_password)
        buyer.read(old, session)
        buyer.read(old, buyer.snapshot_session, 401)
        buyer.login(old, buyer.old_password, 401)
        buyer.read(old, buyer.login(old, new_password))
        pending = challenge(old, relay, buyer.shop, "magic", email)
        neighbor.read(old, neighbor.snapshot_session)
        old.call("PATCH", neighbor.shop.path, fixture.admin, {"status": "archived"})

        stop(old_process)
        stop(fixture.process)
        current_base, _ = fixture.start_smtp_replica(relay.core_env, core)
        current = LoopbackClient(current_base)
        statuses = {row["id"]: row["status"] for row in current.call("GET", "/v1/projects", fixture.admin)}
        require(statuses == {buyer.shop.id: "active", neighbor.shop.id: "archived"}, "Upgrade changed tenant states")
        current.call("PATCH", neighbor.shop.path, fixture.admin, {"status": "active"})
        for account in (buyer, neighbor):
            require(current.call("GET", account.shop.path + "/schema", account.shop.editor) == account.shop.schema,
                    "Upgrade changed a frozen project definition")

        buyer.read(current, session)
        buyer.read(current, buyer.snapshot_session, 401)
        buyer.login(current, buyer.old_password, 401)
        buyer.read(current, buyer.login(current, new_password))
        neighbor.read(current, neighbor.snapshot_session)
        neighbor.read(current, neighbor.login(current, neighbor.old_password))
        neighbor.read(current, session, 401)
        buyer.read(current, neighbor.snapshot_session, 401)
        current.call("POST", neighbor.auth + "verify", data={"token": pending}, expected=401)
        magic = current.call("POST", buyer.auth + "verify", data={"token": pending})
        require(magic["user"] == buyer.profile, "Pre-upgrade magic link changed account identity")
        buyer.read(current, magic["access_token"])
        current.call("POST", buyer.auth + "verify", data={"token": pending}, expected=401)
        return fixture.serialize_report({
            "status": "passed", "mode": "in_place_upgrade", "started_utc": started,
            "completed_utc": datetime.now(timezone.utc).isoformat(), "previous_core_sha256": previous_digest,
            "core_sha256": candidate_digest, "frozen_projects_preserved": 2, "private_receipts_preserved": 2,
            "pre_upgrade_session_http": 200, "current_password_http": 200, "superseded_password_http": 401,
            "revoked_session_http": 401, "pre_upgrade_magic_http": 200, "spent_magic_replay_http": 401,
            "cross_tenant_magic_http": 401, "cross_tenant_sessions_http": 401,
            "archived_tenant_session_and_password_after_reactivation_http": 200,
        })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous-core", type=executable, required=True)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = run(args.previous_core, args.core)
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
