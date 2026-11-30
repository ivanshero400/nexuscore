#!/usr/bin/env python3
"""Recover a logical backup and reconcile account roles against a trusted live source on private networks."""

import argparse
from dataclasses import dataclass
from functools import partial
import json
from pathlib import Path
import secrets
import signal
from urllib.parse import urlencode

from recovery import ROOT, approved_source_keys
from recovery_trust import require
from run_queue_recovery import executable, interrupt
from run_restored_sessions import confirm_recovery_email, dev_link, reset_recovered_login, run_private_restore


SPEC = {"session_access": "assigned_role", "resources": [
    {"name": "receipts", "owner_field": "owner", "fields": [
        {"name": "owner", "type": "uuid", "required": True, "private": True},
        {"name": "title", "type": "text"}, {"name": "released", "type": "boolean"},
        {"name": "internal_note", "type": "text"}]},
    {"name": "applications", "fields": [
        {"name": "title", "type": "text"}, {"name": "pending", "type": "boolean"},
        {"name": "internal_note", "type": "text"}]},
], "policies": {
    "buyer": {"receipts": {"methods": ["GET"], "fields": ["title"], "match": {"released": True}}},
    "reviewer": {"applications": {"methods": ["GET"], "fields": ["title"], "match": {"pending": True}}},
}}


@dataclass
class Tenant:
    path: str
    editor: str
    schema: dict
    limited_keys: dict

    @classmethod
    def create(cls, api, admin, name):
        project = api.call("POST", "/v1/projects", admin, {"name": "restore-roles-" + name})
        editor, path = project["key"], "/v1/projects/" + project["id"]
        api.call("POST", path + "/schema", editor, {"base_version": 0, "spec": SPEC})
        api.call("POST", path + "/freeze", editor, {})
        schema = api.call("GET", path + "/schema", editor)
        require(schema["mode"] == "production", "Expected frozen definition")
        keys = {role: api.call("POST", path + "/keys", editor, {"role": role})["key"]
                for role in ("reader", "role:reviewer")}
        return cls(path, editor, schema, keys)


@dataclass
class Account:
    label: str
    tenant: Tenant
    alias: str
    credentials: dict
    profile: dict
    token: str

    @classmethod
    def create(cls, api, tenant, label, alias):
        credentials = {"email": label + "@example.test", "password": secrets.token_urlsafe(24)}
        auth = tenant.path + "/auth/"
        require(api.call("POST", auth + "register", data=credentials) == {"accepted": True}, "Registration failed")
        challenge = dev_link(api, tenant.path.rsplit("/", 1)[1], credentials["email"], "register")
        session = api.call("POST", auth + "verify", data={"token": challenge, "password": credentials["password"]})
        return cls(label, tenant, alias, credentials, session["user"], session["access_token"])

    @property
    def user_id(self):
        return self.profile["id"]

    @property
    def role_path(self):
        return self.tenant.path + "/users/" + self.user_id + "/role"

    def role(self, api):
        return api.call("GET", self.role_path, self.tenant.editor)

    def set_role(self, api, role):
        if role is None:
            result = api.call("DELETE", self.role_path, self.tenant.editor)
        else:
            result = api.call("PUT", self.role_path, self.tenant.editor, {"role": role})
        require(result == {"role": role, "user_id": self.user_id}, "Editor role change returned unexpected state")

    def login(self, api):
        result = api.call("POST", self.tenant.path + "/auth/login", data=self.credentials)
        require(result["user"] == self.profile, "Fresh session identity differs from snapshot account")
        return result["access_token"]

    def view(self, api, token, status):
        path = self.tenant.path + "/data/" + ("applications" if self.alias == "reviewer" else "receipts")
        rows = api.call("GET", path, token, expected=status)
        if status == 200:
            require(len(rows) == 1 and set(rows[0]) == {"id", "title"} and rows[0]["title"] == self.label,
                    "Unexpected owner, predicate, or private-field projection")
        else:
            require(bool(rows.get("error", {}).get("code")), "Expected structured data denial")
        return status


def seed(api, accounts):
    for account in accounts:
        for visible in (True, False):
            row = {"title": account.label if visible else "withheld", "internal_note": "private"}
            # Each account has a receipt. An active buyer must see only its own released one.
            api.call("POST", account.tenant.path + "/data/receipts", account.tenant.editor,
                     {**row, "owner": account.user_id, "released": visible})
            if account.alias == "reviewer":
                api.call("POST", account.tenant.path + "/data/applications", account.tenant.editor,
                         {**row, "pending": visible})


def check_management(api, who, token, reviews):
    for key in [token, *who.tenant.limited_keys.values()]:
        for method in ("GET", "PUT", "DELETE"):
            api.call(method, who.role_path, key, {"role": who.alias} if method == "PUT" else None, expected=403)
        if reviews:
            api.call("GET", who.tenant.path + "/role-reviews", key, expected=403)
    who.view(api, who.tenant.limited_keys["role:reviewer"], 200)


def review_pages(api, tenant, expected):
    path = tenant.path + "/role-reviews"
    after = None
    items = []
    # Bound traversal and require each continuation to advance exactly one row.
    for _ in range(max(1, len(expected))):
        query = {"limit": 1}
        if after is not None:
            query["after"] = after
        page = api.call("GET", path + "?" + urlencode(query), tenant.editor)
        require(len(page["items"]) == int(bool(expected)), "Unexpected review page length")
        items.extend(page["items"])
        after = page["next_cursor"]
        if after is None:
            break
        require(after == items[-1]["user_id"], "Unexpected review cursor")
    expected_items = [{"user_id": a.user_id, "role": a.alias} for a in sorted(expected, key=lambda a: a.user_id)]
    require(after is None and items == expected_items, "Review inventory differs from project snapshot")


def source_state(api, accounts):
    roles = {}
    for account in accounts:
        assignment = account.role(api)
        expected = None if account.label == "reviewer" else account.alias
        require(assignment == {"user_id": account.user_id, "role": expected}, "Unexpected source editor role")
        roles[account.label] = assignment["role"]
        require(api.call("GET", account.tenant.path + "/auth/me", account.token) == account.profile,
                "Source session changed")
        account.view(api, account.token, 403 if expected is None else 200)
    return roles


def audit(api, tenant):
    return [entry for entry in api.call("GET", tenant.path + "/audit", tenant.editor)
            if entry["event"].startswith("account_role.")]


def scenario(source, admin, backup, restore, baseline):
    shop, neighbor = [Tenant.create(source, admin, label) for label in ("shop", "neighbor")]
    reviewer = Account.create(source, shop, "reviewer", "reviewer")
    buyer = Account.create(source, shop, "buyer", "buyer")
    other = Account.create(source, neighbor, "neighbor", "buyer")
    accounts = (reviewer, buyer, other)
    seed(source, accounts)
    for account in accounts:
        account.set_role(source, account.alias)
        account.view(source, account.token, 200)
    check_management(source, reviewer, reviewer.token, reviews=False)
    source.call("PATCH", neighbor.path, admin, {"status": "archived"})
    backup()
    source.call("PATCH", neighbor.path, admin, {"status": "active"})
    reviewer.set_role(source, None)
    authoritative = source_state(source, accounts)

    inventory = approved_source_keys(source, shop.path, shop.editor, "editor", "reader", "role:reviewer")
    inventory.extend(approved_source_keys(source, neighbor.path, neighbor.editor, "editor"))
    recovered = restore(inventory)
    catalog = {"/v1/projects/" + row["id"]: row["status"] for row in recovered.call("GET", "/v1/projects", admin)}
    require(catalog == {shop.path: "active", neighbor.path: "archived"}, "Restored project statuses differ")
    recovered.call("PATCH", neighbor.path, admin, {"status": "active"})
    for tenant in (shop, neighbor):
        require(recovered.call("GET", tenant.path + "/schema", tenant.editor) == tenant.schema,
                "Restore changed the frozen definition")

    fresh, before, after = {}, {}, {}
    for account in accounts:
        recovered.call("GET", account.tenant.path + "/auth/me", account.token, expected=401)
        account.view(recovered, account.token, 401)
        if (recovered.ops / "confirm-recovery-email.py").is_file():
            current = source.call("GET", account.tenant.path + "/auth/me", account.token)
            require(current == account.profile, "Source role holder identity changed unexpectedly")
            recovered.call("POST", account.tenant.path + "/auth/login", data=account.credentials, expected=401)
            project_id = account.tenant.path.rsplit("/", 1)[1]
            confirm_recovery_email(recovered, project_id, current["id"], current["email"])
            token = reset_recovered_login(recovered, project_id, current)["access_token"]
        else:
            token = account.login(recovered)
        fresh[account.label] = token
        require(recovered.call("GET", account.tenant.path + "/auth/me", token) == account.profile,
                "Restored session identity mismatch")
        source.call("GET", account.tenant.path + "/auth/me", token, expected=401)
        expected = {"user_id": account.user_id, "role": account.alias if baseline else None}
        if not baseline:
            expected["pending_restore_role"] = account.alias
        require(account.role(recovered) == expected, "Unexpected effective or pending assignment at restore")
        before[account.label] = account.view(recovered, token, 200 if baseline else 403)
        restricted = "receipts" if account.alias == "reviewer" else "applications"
        recovered.call("GET", account.tenant.path + "/data/" + restricted, token, expected=403)
    check_management(recovered, reviewer, fresh["reviewer"], reviews=not baseline)
    other.view(recovered, fresh["buyer"], 401)
    buyer.view(recovered, fresh["neighbor"], 401)
    recovered.call("GET", shop.path + "/users/" + other.user_id + "/role", shop.editor, expected=404)
    if not baseline:
        review_pages(recovered, shop, [buyer, reviewer])
        review_pages(recovered, neighbor, [other])
    for account in accounts:
        # A trusted source lookup supplies the decision. The snapshot's role is only a historical hint.
        confirmed = authoritative[account.label]
        previous = audit(recovered, account.tenant)
        account.set_role(recovered, confirmed)
        after[account.label] = account.view(recovered, fresh[account.label], 200 if confirmed else 403)
        first = audit(recovered, account.tenant)
        if not baseline:
            event = ("account_role.assigned " + account.user_id + " " + confirmed if confirmed else
                     "account_role.restore_dismissed " + account.user_id)
            added = [entry["event"] for entry in first if entry not in previous]
            require(len(added) == 1 and added[0].startswith(event + " by ") and
                    added[0].endswith(" reviewed_restore " + account.alias), "Missing audited review decision")
        account.set_role(recovered, confirmed)
        require(account.role(recovered) == {"user_id": account.user_id, "role": confirmed} and
                first == audit(recovered, account.tenant), "Repeating reconciliation changed membership or audit")
        if not baseline and account is reviewer:
            review_pages(recovered, shop, [buyer])
            review_pages(recovered, neighbor, [other])
            buyer.view(recovered, fresh["buyer"], 403)
            other.view(recovered, fresh["neighbor"], 403)
    if not baseline:
        for tenant in (shop, neighbor):
            review_pages(recovered, tenant, [])
    require(authoritative == source_state(source, accounts), "Recovery altered authoritative source roles")
    require(all(source.call("GET", t.path + "/schema", t.editor) == t.schema for t in (shop, neighbor)),
            "Recovery altered source definitions")
    return {"result": "passed", "mode": "baseline" if baseline else "acceptance", "frozen_projects": 2,
            "archived_at_backup": 1, "verified_accounts": len(accounts), "source_current_roles": authoritative,
            "restored_old_session_http": {a.label: 401 for a in accounts}, "fresh_before_decisions_http": before,
            "same_session_after_decisions_http": after, "review_inventory_tested": not baseline,
            "other_project_session_http": 401, "repeated_decisions_audit_unchanged": True,
            "source_sessions_and_grants_preserved": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True, help="Recovered cluster's native Linux core")
    parser.add_argument("--source-core", type=executable, help="Core that creates the source backup (defaults to --core)")
    parser.add_argument("--ops-dir", type=Path, default=ROOT / "ops", help="Trusted logical backup/restore scripts")
    parser.add_argument("--go", default="go", help="Go compiler for the private HTTP client")
    parser.add_argument("--baseline", action="store_true", help="Assert snapshot roles are active after old restore")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    exercise = partial(scenario, baseline=args.baseline)
    result = run_private_restore(args.core, args.ops_dir.resolve(), args.go, exercise, args.source_core)
    report = json.dumps(result, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
