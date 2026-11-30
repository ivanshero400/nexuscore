#!/usr/bin/env python3
"""Exercise real browser passkeys before and after a private bookstore snapshot restore."""

import argparse
from dataclasses import dataclass
from functools import partial
import json
from pathlib import Path
import secrets
import signal

from recovery import ROOT, approved_source_keys
from recovery_trust import require
from run_queue_recovery import executable, interrupt
from run_restored_passwords import Bookstore, Buyer, check_held_mail
from run_restored_sessions import confirm_recovery_email, dev_link, run_private_restore


def magic_sign_in(api, shop, email):
    auth = shop.path + "/auth/"
    require(api.call("POST", auth + "magic", data={"email": email}) == {"accepted": True}, "Magic sign-in refused")
    magic = dev_link(api, shop.id, email, "magic")
    session = api.call("POST", auth + "verify", data={"token": magic})
    replay = api.call("POST", auth + "verify", data={"token": magic}, expected=401)
    require(replay["error"]["code"] == "invalid_credentials", "Magic link could be reused")
    return magic, session


def passwordless_buyer(api, shop):
    magic, session = magic_sign_in(api, shop, "passkey-neighbor@example.test")
    token = session["access_token"]
    receipt = api.call("POST", shop.path + "/data/receipts", token, {"title": "neighbor-book"})
    return Buyer(shop, session["user"], "", token, magic, receipt)


def inventory(api, buyer, session):
    return api.call("GET", buyer.auth + "passkeys", session)["credentials"]


@dataclass
class Credential:
    device: int
    id: str

    @classmethod
    def enroll(cls, api, buyer, session, browser):
        require(inventory(api, buyer, session) == [], "Expected an empty passkey inventory before enrollment")
        flow = api.call("POST", buyer.auth + "passkey_register_start", session, {})
        options = flow["options"]["publicKey"]
        require(options["rp"]["id"] == "localhost" and options["authenticatorSelection"]["userVerification"] == "required",
                "Unexpected RP ID or user-verification policy")
        device = browser.new_device()
        attestation = browser.create(device, flow["options"])
        require(attestation["response"].get("attestationObject"), "No browser authenticator attestation")
        result = api.call("POST", buyer.auth + "passkey_register_finish", session,
                          {"challenge": flow["challenge"], "credential": attestation})
        require(result == {"registered": True} and inventory(api, buyer, session) == [attestation["id"]],
                "Registering a browser passkey did not create the expected credential")
        return cls(device, attestation["id"])

    def assertion(self, api, buyer, browser):
        flow = api.call("POST", buyer.auth + "passkey_login_start", data={})
        credential = browser.get(self.device, flow["options"])
        require(credential["id"] == self.id and credential["response"].get("signature"),
                "Expected a signed assertion from the selected browser authenticator")
        return {"challenge": flow["challenge"], "credential": credential}

    def login(self, api, buyer, browser, *, status=200, held=False):
        proof = self.assertion(api, buyer, browser)
        session = api.call("POST", buyer.auth + "passkey_login_finish", data=proof, expected=status)
        if status == 401:
            require(session["error"]["code"] == "invalid_credentials", "Unexpected signed assertion denial")
            return None
        profile = {"id": buyer.profile["id"]} if held else buyer.profile
        token = session["access_token"]
        require(session["user"] == profile and api.call("GET", buyer.auth + "me", token) == profile,
                "Browser sign-in did not return the expected account")
        receipts = buyer.shop.path + "/data/receipts"
        require(api.call("GET", receipts + "/" + buyer.receipt["id"], token) == buyer.receipt and
                api.call("GET", receipts, token) == [buyer.receipt], "Browser sign-in returned unexpected owner data")
        return token


def scenario(source, admin, backup, restore, *, browser, baseline):
    shop, neighbor = [Bookstore.create(source, admin, name) for name in ("Passkey-books", "Neighbor-books")]
    source.enable_passkeys([shop.id, neighbor.id])
    for tenant in (shop, neighbor):
        require(source.call("GET", tenant.path + "/auth/providers")["passkeys"], "Source RP is unavailable")
    buyer = Buyer.register(source, shop, "passkey-buyer")
    adjacent = passwordless_buyer(source, neighbor)
    accounts = (buyer, adjacent)
    old_keys = [Credential.enroll(source, account, account.snapshot_session, browser) for account in accounts]
    for account, key in zip(accounts, old_keys):
        key.login(source, account, browser)
    saved_proof = old_keys[0].assertion(source, buyer, browser)
    source.call("PATCH", neighbor.path, admin, {"status": "archived"})
    backup()

    source.call("PATCH", neighbor.path, admin, {"status": "active"})
    current_password = secrets.token_urlsafe(24)
    source_session = buyer.finish_reset(source, buyer.reset_challenge(source), current_password)
    require(inventory(source, buyer, source_session) == [], "Reset did not revoke the source passkey")
    old_keys[0].login(source, buyer, browser, status=401)
    buyer.read(source, buyer.snapshot_session, 401)
    source_key = Credential.enroll(source, buyer, source_session, browser)
    source_key.login(source, buyer, browser)
    adjacent_session = old_keys[1].login(source, adjacent, browser)
    authority = [buyer.read(source, buyer.login(source, current_password)), adjacent.read(source, adjacent_session)]
    retained = []
    for tenant in (shop, neighbor):
        retained.extend(approved_source_keys(source, tenant.path, tenant.editor, "editor"))
    recovered = restore(retained)
    require({p["id"]: p["status"] for p in recovered.call("GET", "/v1/projects", admin)} ==
            {shop.id: "active", neighbor.id: "archived"}, "Restore lost bookstore archive status")
    recovered.call("PATCH", neighbor.path, admin, {"status": "active"})
    buyer.login(recovered, buyer.old_password, 401)
    buyer.login(recovered, current_password, 401)
    for account in accounts:
        require(recovered.call("GET", account.auth + "providers")["passkeys"], "Recovered RP is unavailable")
        account.read(recovered, account.snapshot_session, 401)
        check_held_mail(recovered, account, ("magic", "recover"))
    stale = recovered.call("POST", buyer.auth + "passkey_login_finish", data=saved_proof, expected=401)
    require(stale["error"]["code"] == "invalid_credentials", "Pre-backup ceremony revived")
    source_key.login(recovered, buyer, browser, status=401)

    snapshot_status = 200 if baseline else 401
    for account, key in zip(accounts, old_keys):
        key.login(recovered, account, browser, status=snapshot_status, held=baseline)
    old_keys[0].login(recovered, adjacent, browser, status=401)

    new_keys = []
    for account, key, verified in zip(accounts, old_keys, authority):
        confirm_recovery_email(recovered, account.shop.id, verified["id"], verified["email"])
        if not baseline:
            key.login(recovered, account, browser, status=401)
        if account is adjacent:
            _, session = magic_sign_in(recovered, account.shop, verified["email"])
            enrollment_session = session["access_token"]
            require(session["user"] == verified and account.read(recovered, enrollment_session) == verified,
                    "Passwordless recovery did not restore the verified buyer and original receipt")
            expected_keys = [key.id] if baseline else []
            require(inventory(recovered, account, enrollment_session) == expected_keys,
                    "Unexpected neighbor credential inventory after mailbox confirmation")
            removal = recovered.call("POST", account.auth + "passkey_remove", enrollment_session, {"id": key.id})
            require(removal == {"removed": baseline}, "Neighbor credential removal disagreed with its inventory")
        else:
            recovered_password = secrets.token_urlsafe(24)
            enrollment_session = account.finish_reset(recovered, account.reset_challenge(recovered), recovered_password)
        fresh = Credential.enroll(recovered, account, enrollment_session, browser)
        new_keys.append(fresh)
        token = fresh.login(recovered, account, browser)
        account.read(source, token, 401)
        key.login(recovered, account, browser, status=401)
        fresh.login(source, account, browser, status=401)
        require(recovered.call("GET", account.shop.path + "/schema", account.shop.editor) == account.shop.schema,
                "Recovery changed the frozen bookstore definition")
    new_keys[0].login(recovered, adjacent, browser, status=401)
    all_ids = [key.id for key in (*old_keys, source_key, *new_keys)]
    require(len(set(all_ids)) == len(all_ids), "Historical and newly enrolled authenticator IDs must be distinct")
    for account, key, session in ((buyer, source_key, source_session), (adjacent, old_keys[1], adjacent_session)):
        require(inventory(source, account, session) == [key.id], "Recovery changed a source credential inventory")
        key.login(source, account, browser)

    return {"result": "passed", "mode": "baseline" if baseline else "acceptance",
            "frozen_bookstores": 2, "passwordless_neighbor_archived_at_backup": True,
            "passwordless_neighbor_recovery": {"method": "confirmed_email_magic_link", "link_replay_http": 401,
                "original_account_and_receipt": True, "historical_credential_removed": removal["removed"],
                "new_passkey_read_original_receipt": True},
            "source_reset_revoked_historical_key_http": 401, "historical_password_on_restore_http": 401,
            "saved_ceremony_after_restore_http": 401, "post_snapshot_source_key_on_restore_http": 401,
            "historical_signed_login_on_restore_http": {"reset_buyer": snapshot_status, "neighbor": snapshot_status},
            "historical_signed_session_read_receipt_while_email_held": baseline,
            "held_email_reset_mail_deliveries": 0, "verified_current_accounts_reenrolled": len(new_keys),
            "historical_key_after_reenrollment_http": 401, "fresh_signature_read_own_receipt": True,
            "distinct_browser_credential_ids": len(set(all_ids)), "foreign_project_signed_login_http": 401,
            "restored_keys_on_source_http": 401, "source_credential_inventories_preserved": True,
            "origin": browser.origin, "chromium_version": browser.version, "browser_counts": browser.counts()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--source-core", type=executable)
    parser.add_argument("--ops-dir", type=Path, default=ROOT / "ops")
    parser.add_argument("--chromium", type=executable, required=True)
    parser.add_argument("--go", default="go")
    parser.add_argument("--baseline", action="store_true", help="Assert the previous restore retained enrolled passkeys")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    from passkey_browser import passkey_browser

    with passkey_browser(args.chromium) as browser:
        result = run_private_restore(args.core, args.ops_dir.resolve(), args.go,
                                     partial(scenario, browser=browser, baseline=args.baseline), args.source_core,
                                     passkey_origin=browser.origin)
    report = json.dumps(result, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
