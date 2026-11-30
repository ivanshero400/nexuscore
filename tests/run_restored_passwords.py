#!/usr/bin/env python3
"""Verify password recovery authority on isolated logical restores using two real bookstores."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
import hashlib
import json
from pathlib import Path
import secrets
import signal
from threading import Barrier

from recovery import ROOT, approved_source_keys, cmd
from recovery_trust import require
from run_queue_recovery import executable, interrupt
from run_restored_sessions import dev_link, run_private_restore


SCHEMA = {"resources": [{"name": "receipts", "owner_field": "buyer", "fields": [
    {"name": "buyer", "type": "uuid", "required": True, "private": True},
    {"name": "title", "type": "text", "required": True},
]}]}


@dataclass
class Bookstore:
    id: str
    editor: str = field(repr=False)
    schema: dict = field(repr=False)

    @classmethod
    def create(cls, api, admin, name):
        project = api.call("POST", "/v1/projects", admin, {"name": name})
        project_id, editor = project["id"], project["key"]
        path = "/v1/projects/" + project_id
        api.call("POST", path + "/schema", editor, {"base_version": 0, "spec": SCHEMA})
        api.call("POST", path + "/freeze", editor, {})
        schema = api.call("GET", path + "/schema", editor)
        require(schema["mode"] == "production", "Expected a frozen project")
        return cls(project_id, editor, schema)

    @property
    def path(self):
        return "/v1/projects/" + self.id


@dataclass
class Buyer:
    shop: Bookstore
    profile: dict = field(repr=False)
    old_password: str = field(repr=False)
    snapshot_session: str = field(repr=False)
    magic: str = field(repr=False)
    receipt: dict = field(repr=False)

    @property
    def email(self):
        return self.profile["email"]

    @property
    def auth(self):
        return self.shop.path + "/auth/"

    @classmethod
    def register(cls, api, shop, label):
        email = label + "@example.test"
        password = secrets.token_urlsafe(24)
        auth = shop.path + "/auth/"
        accepted = api.call("POST", auth + "register", data={"email": email, "password": password})
        require(accepted == {"accepted": True}, "Registration was refused")
        verification = dev_link(api, shop.id, email, "register")
        session = api.call("POST", auth + "verify", data={"token": verification, "password": password})
        receipt = api.call("POST", shop.path + "/data/receipts", session["access_token"], {"title": "book-" + label})
        api.call("POST", auth + "magic", data={"email": email})
        return cls(shop, session["user"], password, session["access_token"], dev_link(api, shop.id, email, "magic"),
                   receipt)

    def login(self, api, password, status=200):
        session = api.call("POST", self.auth + "login", data={"email": self.email, "password": password}, expected=status)
        if status == 200:
            require(session["user"] == self.profile, "Password login changed the account identity")
            return session["access_token"]
        require(session.get("error", {}).get("code") == "invalid_credentials", "Password denial was not generic")
        return None

    def reset_challenge(self, api):
        accepted = api.call("POST", self.auth + "recover", data={"email": self.email})
        require(accepted == {"accepted": True}, "Recovery request did not follow its public contract")
        return dev_link(api, self.shop.id, self.email, "recover")

    def finish_reset(self, api, challenge, password):
        session = api.call("POST", self.auth + "verify", data={"token": challenge, "password": password})
        require(session["user"] == self.profile, "Password reset changed the account identity")
        api.call("POST", self.auth + "verify", data={"token": challenge, "password": password}, expected=401)
        return session["access_token"]

    def read(self, api, token, status=200):
        profile = api.call("GET", self.auth + "me", token, expected=status)
        data = self.shop.path + "/data/receipts"
        receipt = api.call("GET", data + "/" + self.receipt["id"], token, expected=status)
        if status == 200:
            require(profile == self.profile and receipt == self.receipt, "Expected the same account and receipt")
            require(api.call("GET", data, token) == [self.receipt], "Unexpected receipt in owner projection")
        return profile


def confirm(api, buyer, profile, *, success=True):
    from run_restored_sessions import confirm_recovery_email
    confirm_recovery_email(api, buyer.shop.id, profile["id"], profile["email"], expected=success)


def confirmation_events(api, buyer):
    generation = api.recovery_project.removeprefix("nexus-restore-")
    event = f"identity.email_restore_confirmed {buyer.profile['id']} generation={generation}"
    entries = api.call("GET", buyer.shop.path + "/audit", buyer.shop.editor)
    return sum(entry["event"] == event for entry in entries)


def check_confirmation_rollback(api, buyer, profile):
    def sql(statement):
        return cmd(["docker", "exec", "-i", "--user", "postgres", api.recovery_project + "-db-1",
                    "psql", "-XqAtw", "-U", "postgres", "-d", "nx_" + buyer.shop.id, "-v", "ON_ERROR_STOP=1",
                    "-v", "buyer_id=" + profile["id"]], data=statement.encode()).stdout.strip()

    # The join proves the hold still belongs to the original account. Each of the
    # three pre-confirmation requests already left a per-address quota marker.
    held_state = """
        SELECT u.email IS NULL, u.password_hash IS NULL AND u.password_salt IS NULL,
               (SELECT count(*) FROM nexus.auth_challenges c WHERE c.email=h.email)
        FROM nexus.auth_users u JOIN nexus.auth_email_reviews h ON h.user_id=u.id
        WHERE u.id=:'buyer_id'::uuid;
    """
    require(sql(held_state) == b"t|t|3", "Expected a held account with all three quota markers")
    sql("""ALTER TABLE nexus.audit ADD CONSTRAINT drill_refuse_email_confirmation
           CHECK (split_part(event, ' ', 1) <> 'identity.email_restore_confirmed') NOT VALID;""")
    try:
        confirm(api, buyer, profile, success=False)
        require(sql(held_state) == b"t|t|3", "Failed audit did not roll back the account and its pending challenges")
        require(confirmation_events(api, buyer) == 0, "Failed confirmation produced an audit event")
        buyer.login(api, buyer.old_password, 401)
        check_held_mail(api, buyer, ("recover",))
    finally:
        sql("ALTER TABLE nexus.audit DROP CONSTRAINT drill_refuse_email_confirmation;")


def confirm_concurrently(api, buyer, profile):
    start = Barrier(2, timeout=15)

    def operator():
        start.wait()
        confirm(api, buyer, profile)

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(operator) for _ in range(2)]
        for job in jobs:
            job.result()
    require(confirmation_events(api, buyer) == 1, "Concurrent confirmations must record a single audit event")


def mailbox_count(api):
    # Both positive and held requests use the same private development mailbox.
    result = cmd(["docker", "exec", api.container, "sh", "-ec", "find /run/mail -type f -name 'identity-*.json' | wc -l"])
    return int(result.stdout)


def check_held_mail(api, buyer, purposes=("register", "magic", "recover")):
    before = mailbox_count(api)
    for purpose in purposes:
        body = {"email": buyer.email}
        if purpose == "register":
            body["password"] = secrets.token_urlsafe(24)
        require(api.call("POST", buyer.auth + purpose, data=body) == {"accepted": True},
                "An account on hold produced an identifying HTTP response")
    require(mailbox_count(api) == before, "An unconfirmed mailbox received a new sign-in or registration link")


def scenario(source, admin, backup, restore, *, baseline):
    shop, neighbor = [Bookstore.create(source, admin, name) for name in ("Restore-private-books", "Neighbor-books")]
    changed = Buyer.register(source, shop, "changed")
    unaffected = Buyer.register(source, shop, "unaffected")
    other = Buyer.register(source, neighbor, "neighbor")
    accounts = [("changed", changed), ("unaffected", unaffected), ("neighbor", other)]
    for _, buyer in accounts:
        buyer.read(source, buyer.snapshot_session)
    source.call("PATCH", neighbor.path, admin, {"status": "archived"})
    backup()
    source.call("PATCH", neighbor.path, admin, {"status": "active"})
    current_password = secrets.token_urlsafe(24)
    reset_session = changed.finish_reset(source, changed.reset_challenge(source), current_password)
    changed.read(source, reset_session)
    changed.read(source, changed.snapshot_session, 401)
    changed.login(source, changed.old_password, 401)
    current_sessions = {label: buyer.login(source, current_password if buyer is changed else buyer.old_password)
                        for label, buyer in accounts}
    authority = {label: buyer.read(source, current_sessions[label]) for label, buyer in accounts}

    credentials = []
    for tenant in (shop, neighbor):
        credentials.extend(approved_source_keys(source, tenant.path, tenant.editor, "editor"))
    recovered = restore(credentials)
    projects = {p["id"]: p["status"] for p in recovered.call("GET", "/v1/projects", admin)}
    require(projects == {shop.id: "active", neighbor.id: "archived"}, "Recovered project status differs from backup")
    recovered.call("PATCH", neighbor.path, admin, {"status": "active"})
    old_status = 200 if baseline else 401
    for _, buyer in accounts:
        buyer.read(recovered, buyer.snapshot_session, 401)
        recovered.call("POST", buyer.auth + "verify", data={"token": buyer.magic}, expected=401)
        session = buyer.login(recovered, buyer.old_password, old_status)
        if baseline:
            buyer.read(recovered, session)
        else:
            check_held_mail(recovered, buyer)
    changed.login(recovered, current_password, 401)

    if not baseline:
        # Current source identities are held separately from the recovered cluster.
        confirm(recovered, changed, {**authority["changed"], "email": unaffected.email}, success=False)
        confirm(recovered, other, authority["changed"], success=False)
        check_confirmation_rollback(recovered, changed, authority["changed"])
        for label, buyer in accounts:
            if buyer is other:
                recovered.call("PATCH", neighbor.path, admin, {"status": "archived"})
            if buyer is changed:
                confirm_concurrently(recovered, buyer, authority[label])
            else:
                confirm(recovered, buyer, authority[label])
            if buyer is other:
                recovered.call("PATCH", neighbor.path, admin, {"status": "active"})
            buyer.login(recovered, buyer.old_password, 401)
            challenge = buyer.reset_challenge(recovered)
            # A verified replay must leave a legitimate in-progress reset and the new session intact.
            confirm(recovered, buyer, authority[label])
            replacement = secrets.token_urlsafe(24)
            session = buyer.finish_reset(recovered, challenge, replacement)
            confirm(recovered, buyer, authority[label])
            require(confirmation_events(recovered, buyer) == 1, "A confirmation retry added a duplicate audit event")
            buyer.read(recovered, session)
            buyer.read(recovered, buyer.login(recovered, replacement))
            buyer.login(recovered, buyer.old_password, 401)
            buyer.login(source, replacement, 401)
            buyer.read(source, session, 401)
            (other if buyer.shop is shop else changed).read(recovered, session, 401)
            if buyer is changed:
                changed.login(recovered, current_password, 401)
                check_held_mail(recovered, unaffected, ("recover",))
    for tenant in (shop, neighbor):
        for api in (source, recovered):
            require(api.call("GET", tenant.path + "/schema", tenant.editor) == tenant.schema,
                    "Frozen definition changed during recovery")
    for label, buyer in accounts:
        buyer.read(source, current_sessions[label])
        buyer.read(source, buyer.login(source, current_password if buyer is changed else buyer.old_password))
        buyer.read(source, buyer.snapshot_session, 401 if buyer is changed else 200)
    changed.login(source, changed.old_password, 401)

    return {"result": "passed", "mode": "baseline" if baseline else "acceptance",
            "frozen_stores": 2, "verified_buyers": 3, "archived_at_backup": 1,
            "changed_source_password_http": {"historical": 401, "current": 200},
            "changed_recovered_password_http": {"historical": old_status, "source_current": 401},
            "unchanged_recovered_password_http": {label: old_status for label in ("unaffected", "neighbor")},
            "recovered_snapshot_sessions_http": 401, "recovered_snapshot_magic_http": 401,
            "historical_password_read_private_receipt": baseline, "source_unchanged": True,
            "current_authority": None if baseline else {
                "checked_source_profiles": len(authority), "held_mail_deliveries": 0,
                "mismatched_address_refused": True, "other_project_user_refused": True,
                "failed_audit_preserved_hold_password_and_pending_challenges": True,
                "audit_events_after_failed_confirmation": 0, "concurrent_confirmations_succeeded": 2,
                "audit_events_after_concurrent_confirmations": 1, "audit_events_after_reset_and_retry": 1,
                "confirmed_while_archived": True, "replacement_password_login_http": 200,
                "original_account_and_receipt_preserved": True, "cross_project_session_http": 401,
                "cross_cluster_session_http": 401, "replayed_confirmation_preserves_reset_and_session": True}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--source-core", type=executable)
    parser.add_argument("--ops-dir", type=Path, default=ROOT / "ops")
    parser.add_argument("--go", default="go")
    parser.add_argument("--baseline", action="store_true", help="Reproduce the historical password behavior")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    ops = args.ops_dir.resolve()
    result = run_private_restore(args.core, ops, args.go, partial(scenario, baseline=args.baseline), args.source_core)
    if not args.baseline:
        helper = ops / "confirm-recovery-email.py"
        result["confirm_helper_sha256"] = hashlib.sha256(helper.read_bytes()).hexdigest()
    report = json.dumps(result, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
