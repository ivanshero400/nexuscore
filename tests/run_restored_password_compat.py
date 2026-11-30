#!/usr/bin/env python3
"""Check the current restore procedure with the previous API executable on both clusters."""

import argparse
import json
from pathlib import Path
import secrets
import signal

from recovery import ROOT, approved_source_keys, cmd
from recovery_trust import require
from run_queue_recovery import executable, interrupt
from run_restored_passwords import Bookstore, Buyer
from run_restored_sessions import confirm_recovery_email, dev_link, run_private_restore


def held_accounts(recovered, project_id):
    # This isolated tenant started with one account. Count only, without collecting credentials.
    query = """SELECT count(*), count(email), (SELECT count(*) FROM nexus.auth_email_reviews),
                      (SELECT count(*) FROM nexus.auth_sessions) FROM nexus.auth_users"""
    result = cmd(["docker", "exec", "--user", "postgres", recovered.recovery_project + "-db-1",
                  "psql", "-XAt", "-U", "postgres", "-d", "nx_" + project_id, "-c", query])
    require(result.stdout.strip() == b"1|0|1|0", "Expected the original held account and no live session")


def scenario(source, admin, backup, restore):
    shop = Bookstore.create(source, admin, "Previous-API-bookstore")
    buyer = Buyer.register(source, shop, "previous-api")
    buyer.read(source, buyer.snapshot_session)
    backup()
    current = buyer.read(source, buyer.login(source, buyer.old_password))
    recovered = restore(approved_source_keys(source, shop.path, shop.editor, "editor"))
    buyer.login(recovered, buyer.old_password, 401)
    buyer.read(recovered, buyer.snapshot_session, 401)
    recovered.call("POST", buyer.auth + "verify", data={"token": buyer.magic}, expected=401)

    preconfirm = {}
    statuses = {}
    for purpose in ("register", "magic"):
        payload = {"email": buyer.email}
        verification = {}
        if purpose == "register":
            verification["password"] = payload["password"] = secrets.token_urlsafe(24)
        require(recovered.call("POST", buyer.auth + purpose, data=payload) == {"accepted": True},
                "Previous API did not accept the email challenge")
        verification["token"] = dev_link(recovered, shop.id, buyer.email, purpose)
        preconfirm[purpose] = verification
        status, raw = recovered.raw("POST", buyer.auth + "verify", data=json.dumps(verification).encode())
        code = json.loads(raw).get("error", {}).get("code")
        require((status, code) in ((401, "invalid_credentials"), (503, "identity_unavailable")),
                "A held challenge must yield a generic rejection on the previous API")
        statuses[purpose] = {"http": status, "code": code}
    held_accounts(recovered, shop.id)
    buyer.read(recovered, buyer.snapshot_session, 401)
    buyer.login(recovered, preconfirm["register"]["password"], 401)

    confirm_recovery_email(recovered, shop.id, current["id"], current["email"])
    for verification in preconfirm.values():
        result = recovered.call("POST", buyer.auth + "verify", data=verification, expected=401)
        require(result["error"]["code"] == "invalid_credentials", "Pre-confirmation email challenge revived")
    buyer.login(recovered, buyer.old_password, 401)
    replacement = secrets.token_urlsafe(24)
    session = buyer.finish_reset(recovered, buyer.reset_challenge(recovered), replacement)
    buyer.read(recovered, session)
    buyer.read(recovered, buyer.login(recovered, replacement))
    buyer.read(source, session, 401)
    buyer.read(source, buyer.snapshot_session)
    require(recovered.call("GET", shop.path + "/schema", shop.editor) == shop.schema, "Frozen schema changed")
    return {"result": "passed", "mode": "previous_api_current_restore", "historical_password_http": 401,
            "historical_session_owner_record_http": 401, "historical_magic_http": 401,
            "previous_api_delivered": list(preconfirm), "held_challenge_redemptions": statuses,
            "accounts_before_confirmation": 1, "active_email_bindings_before_confirmation": 0,
            "sessions_before_confirmation": 0, "preconfirm_links_after_confirmation_http": 401,
            "postconfirm_reset_preserved_account_and_owner_record": True, "source_session_preserved": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable, help="Previous NexusCore binary")
    parser.add_argument("--go", default="go")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run_private_restore(args.core, ROOT / "ops", args.go, scenario)
    report = json.dumps(result, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
