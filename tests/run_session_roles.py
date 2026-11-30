#!/usr/bin/env python3
"""Exercise account roles through two HTTP replicas and two frozen projects on private PostgreSQL."""

import argparse
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import secrets
import signal
from tempfile import TemporaryDirectory

from local_client import Api, Project
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core


def definition(assigned):
    owner = {"name": "owner", "type": "uuid", "required": True, "private": True}
    active = {"name": "active", "type": "boolean"}
    spec = {"resources": [
        {"name": "imprints", "owner_field": "owner", "fields": [
            owner, {"name": "name", "type": "text"}]},
        {"name": "listings", "owner_field": "owner", "fields": [
            owner, active, {"name": "title", "type": "text"}, {"name": "seller_note", "type": "text"},
            {"name": "imprint", "type": "uuid", "references": "imprints"}]},
        {"name": "catalog", "fields": [active, {"name": "title", "type": "text"}]},
    ], "policies": {
        "seller": {
            "listings": {"methods": ["GET", "POST", "PATCH"], "fields": ["title", "seller_note", "imprint"],
                         "match": {"active": True}},
            "imprints": {"methods": ["GET"], "fields": ["name"]},
            "catalog": {"methods": ["GET"], "fields": ["title"], "match": {"active": True}},
        },
        "reviewer": {"listings": {"methods": ["GET"], "fields": ["title"], "match": {"active": True}}},
    }}
    if assigned:
        spec["session_access"] = "assigned_role"
    return spec


def request(api, method, path, body=None, *, status=(200,), headers=None):
    code, raw = api.raw(method, path, body, headers=headers)
    result = json.loads(raw)
    if code not in status:
        error = result.get("error", {}).get("code") if isinstance(result, dict) else None
        raise AssertionError(f"{method} {path} returned {code} ({error}), expected {status}")
    return code, result


def member(stack, setup, mailbox, project, first_base):
    email = f"{secrets.token_hex(8)}@example.test"
    anon = stack.enter_context(closing(Api(setup)))
    session_path = project.path + "/auth/"
    anon.call("POST", session_path + "magic", {"email": email})
    messages = [json.loads(p.read_bytes()) for p in mailbox.glob("identity-*.json")]
    found = [msg["token"] for msg in messages if msg["to"] == email and msg["purpose"] == "magic"
             and msg["project"] == project.path.rsplit("/", 1)[1]]
    verify(len(found) == 1, "Expected one delivered email verification link")
    issued = anon.call("POST", session_path + "verify", {"token": found[0]})
    user = issued["user"]["id"]
    clients = [stack.enter_context(closing(Api(base, issued["access_token"]))) for base in (first_base, setup)]
    verify(all(c.call("GET", session_path + "me")["id"] == user for c in clients),
           "Replicas disagreed on a verified customer")
    return user, clients


def run(core, baseline, previous):
    started = datetime.now(timezone.utc).isoformat()
    with private_database_core(core, provision_core=previous) as fixture, TemporaryDirectory() as tmp, ExitStack() as stack:
        primary = fixture.base
        legacy = None
        if previous:
            # The previous binary opens the empty installation and freezes its legacy project first.
            legacy = Project(primary, fixture.admin, "legacy-market")
            stack.callback(legacy.editor.close)
            stack.callback(legacy.deploy.close)
            legacy.provision(definition(False))
            legacy.editor.call("POST", legacy.path + "/freeze", {})
            primary, _ = fixture.start_replica()
        shop = Project(primary, fixture.admin, "book-market")
        neighbour = Project(primary, fixture.admin, "other-book-market")
        snapshot = []
        for p in (shop, neighbour):
            stack.callback(p.editor.close)
            stack.callback(p.deploy.close)
            p.provision(definition(not baseline))
            p.editor.call("POST", p.path + "/freeze", {})
            snapshot.append(p.editor.call("GET", p.path + "/schema"))
        verify(all(s["mode"] == "production" for s in snapshot), "Projects were not frozen")

        mailbox = Path(tmp)
        projects = [shop, neighbour] + ([legacy] if previous else [])
        setup, _ = fixture.start_passkey_replica([p.path.rsplit("/", 1)[1] for p in projects],
                                                 "https://localhost:9443", mailbox)
        alice, (seller, peer) = member(stack, setup, mailbox, shop, primary)
        bob, (second, _) = member(stack, setup, mailbox, shop, primary)
        cara, (third, _) = member(stack, setup, mailbox, neighbour, primary)
        verify(len({alice, bob, cara}) == 3, "Expected three distinct verified identities")
        service = shop.issue("role:seller")
        stack.callback(service.close)
        seeded = {}
        imprints = {}
        for label, owner_id in (("first", alice), ("second", bob)):
            imprints[label] = shop.editor.call("POST", shop.data("imprints"), {"owner": owner_id, "name": label})["id"]
        for label, owner_id, imprint, active in (("A", alice, "first", True), ("B", bob, "second", True),
                                                ("Unlisted", alice, "first", False), ("Joint", alice, "second", True)):
            row = shop.editor.call("POST", shop.data("listings"), {"title": label, "owner": owner_id, "active": active,
                                   "seller_note": "internal", "imprint": imprints[imprint]})
            seeded[label] = shop.data("listings", row["id"])
        for label, active in (("Released", True), ("Scheduled", False)):
            shop.editor.call("POST", shop.data("catalog"), {"title": label, "active": active})

        listing = shop.data("listings")
        catalog = shop.data("catalog")
        endpoint = shop.path + "/users/" + alice + "/role"
        service_rows = service.call("GET", listing)
        verify({r["title"] for r in service_rows} == {"A", "B", "Joint"}, "Service key policy changed")
        report = {"mode": "baseline" if baseline else "acceptance", "started_utc": started,
                  "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(), "frozen_projects": len(projects),
                  "verified_accounts": 4 if previous else 3, "api_replicas": 3 if previous else 2}
        if baseline:
            personal = seller.call("GET", listing)
            verify({r["title"] for r in personal} == {"A", "Joint", "Unlisted"},
                   "Legacy account should see its own rows without service-key predicates")
            grant_status, _ = request(shop.editor, "PUT", endpoint, {"role": "seller"}, status=(404,))
            catalog_status, _ = request(seller, "GET", catalog, status=(404, 403))
            report["legacy"] = {"editor_assignment_http": grant_status, "session_catalog_http": catalog_status,
                                "session_listing_titles": sorted(r["title"] for r in personal),
                                "service_listing_titles": sorted(r["title"] for r in service_rows)}
        else:
            exercise(shop, neighbour, seller, peer, second, third, service, endpoint, alice, bob, cara,
                     listing, catalog, seeded, imprints, report)

        if previous:
            original_id, (original, _) = member(stack, setup, mailbox, legacy, fixture.base)
            original_row = original.call("POST", legacy.data("listings"), {"title": "Earlier edition"})
            path = legacy.data("listings", original_row["id"])
            verify(original.call("GET", path) == original_row and
                   legacy.editor.call("GET", path)["owner"] == original_id, "Legacy owner route changed")
            with closing(Api(fixture.base, seller.token)) as old_reader:
                refused, _ = request(old_reader, "GET", seeded["A"], status=(403, 404, 409, 500, 503))
            report["mixed_version"] = {"previous_core_sha256": hashlib.sha256(Path(previous).read_bytes()).hexdigest(),
                                       "previous_replica_opted_in_owner_read_http": refused,
                                       "previous_replica_legacy_owner_read_http": 200}

        verify([p.editor.call("GET", p.path + "/schema") for p in (shop, neighbour)] == snapshot,
               "Membership operations changed a frozen project definition")
        verify(seller.call("GET", shop.path + "/auth/me")["id"] == alice and
               third.call("GET", neighbour.path + "/auth/me")["id"] == cara, "Account identity changed")
        report.update({"frozen_definitions_preserved": True, "result": "passed"})
        return fixture.serialize_report(report)


def exercise(shop, neighbour, seller, peer, second, third, service, endpoint, alice, bob, cara,
             listing, catalog, seeded, imprints, report):
    def assigned(api, method, path, user, role):
        args = {"role": role} if method == "PUT" else None
        value = api.call(method, path, args)
        verify(value == {"user_id": user, "role": role}, "Membership response has unexpected fields or role")

    def denied(api, method, path, body=None, *, statuses=(403,), headers=None):
        status, value = request(api, method, path, body, status=statuses, headers=headers)
        verify(isinstance(value.get("error", {}).get("code"), str), "Denial lacks a structured error")
        return status

    def empty_contract(api):
        schema = api.call("GET", shop.path + "/schema")["spec"]
        contract = api.call("GET", shop.path + "/openapi")
        verify(schema["resources"] == [] and not schema.get("policies"), "Unassigned account saw resource definitions")
        verify(not any(path.startswith("/data/") for path in contract["paths"]), "Unassigned account saw data paths")
        denied(api, "GET", shop.path + "/schema?resource=listings", statuses=(403, 404))

    empty_contract(seller)
    before = denied(seller, "GET", listing, statuses=(403, 404))
    denied(seller, "GET", catalog, statuses=(403, 404))
    denied(seller, "POST", listing, {"title": "unauthorized"}, statuses=(403, 404))
    query_path = shop.path + "/query"
    query = {"resource": "listings", "fields": ["title"], "include": [{"via": "imprint", "fields": ["name"]}]}
    denied(seller, "POST", query_path, query, statuses=(403, 404))
    assigned(shop.editor, "GET", endpoint, alice, None)
    for candidate in (seller, service, shop.deploy):
        for method in ("GET", "PUT", "DELETE"):
            denied(candidate, method, endpoint, {"role": "seller"} if method == "PUT" else None)
    foreign_management = denied(shop.editor, "PUT", shop.path + "/users/" + cara + "/role",
                                {"role": "seller"}, statuses=(404,))
    bad, value = request(shop.editor, "PUT", endpoint, {"role": "undefined"}, status=(400,))
    verify(value["error"]["code"] == "unknown_role", "Wrong unknown-role diagnostic")
    assigned(shop.editor, "PUT", endpoint, alice, "seller")
    assigned(shop.editor, "PUT", endpoint, alice, "seller")
    assigned(shop.editor, "GET", endpoint, alice, "seller")
    assigned(shop.editor, "PUT", shop.path + "/users/" + bob + "/role", bob, "seller")
    remote = neighbour.path + "/users/" + cara + "/role"
    assigned(neighbour.editor, "PUT", remote, cara, "seller")

    visible = peer.call("GET", listing)
    verify({r["title"] for r in visible} == {"A", "Joint"} and all(
        set(r) == {"id", "title", "seller_note", "imprint"} for r in visible),
        "Seller projection, static predicate or ownership failed")
    verify({r["title"] for r in second.call("GET", listing)} == {"B"}, "Second seller read another seller's listing")
    verify([r["title"] for r in peer.call("GET", catalog)] == ["Released"], "Public catalog grant/filter failed")
    denied(seller, "GET", seeded["B"], statuses=(404,))
    denied(seller, "PATCH", seeded["B"], {"title": "edited"}, statuses=(404,))
    denied(seller, "DELETE", seeded["A"])
    denied(seller, "GET", listing + "?fields=owner", statuses=(400, 403))
    denied(seller, "PATCH", seeded["A"], {"owner": bob}, statuses=(400, 403))
    denied(seller, "POST", listing, {"title": "wrong imprint", "imprint": imprints["second"]}, statuses=(400, 403))
    denied(seller, "GET", neighbour.data("listings"), statuses=(401, 403))
    denied(third, "GET", listing, statuses=(401, 403))

    schema = peer.call("GET", shop.path + "/schema?resource=listings")["spec"]["resources"][0]
    verify({f["name"] for f in schema["fields"]} == {"title", "seller_note", "imprint"}, "Schema projection mismatch")
    contract = peer.call("GET", shop.path + "/openapi")
    verify(set(contract["paths"]["/data/listings"]) == {"get", "post"} and
           "delete" not in contract["paths"]["/data/listings/{id}"] and
           set(contract["components"]["schemas"]["listingsInput"]["properties"]) == {"title", "seller_note", "imprint"},
           "OpenAPI methods or fields mismatch")
    page = peer.call("POST", query_path, query)
    joins = {r["data"]["title"]: r["related"]["imprint"] for r in page["items"]}
    verify(joins == {"A": {"name": "first"}, "Joint": None}, "Related read leaked a foreign imprint")
    cursor_query = {"resource": "listings", "fields": ["title"], "limit": 1}
    cursor = seller.call("POST", query_path, cursor_query)["next_cursor"]

    body = {"title": "Draft", "seller_note": "editorial", "imprint": imprints["first"]}
    headers = {"Idempotency-Key": "listing-create"}
    record = seller.call("POST", listing, body, headers=headers)
    verify(peer.call("POST", listing, body, headers=headers) == record, "Replica changed a replayed write")
    saved = shop.editor.call("GET", shop.data("listings", record["id"]))
    verify(saved["owner"] == alice and saved["active"] is True, "Server-managed owner or match value changed")
    # Revisiting a stored response must still respect the current owner and row filter.
    projected_path = seeded["A"] + "?fields=seller_note"
    update = {"seller_note": "updated"}
    update_key = {"Idempotency-Key": "projected-patch"}
    projected = seller.call("PATCH", projected_path, update, headers=update_key)
    verify(projected == update and peer.call("PATCH", projected_path, update, headers=update_key) == update,
           "The first response and replay must preserve the requested projection")
    shop.editor.call("PATCH", seeded["A"], {"active": False})
    moved_outside_filter = denied(peer, "PATCH", projected_path, update, statuses=(403, 404), headers=update_key)
    shop.editor.call("PATCH", seeded["A"], {"active": True})
    draft = shop.data("listings", record["id"])
    shop.editor.call("PATCH", draft, {"owner": bob})
    moved_to_other_owner = denied(peer, "POST", listing, body, statuses=(403, 404), headers=headers)
    shop.editor.call("PATCH", draft, {"owner": alice})
    verify(peer.call("POST", listing, body, headers=headers) == record, "Restored owner scope changed receipt")

    assigned(shop.editor, "PUT", endpoint, alice, "reviewer")
    assigned(shop.editor, "GET", endpoint, alice, "reviewer")
    reviewer = peer.call("GET", listing)
    verify({r["title"] for r in reviewer} == {"A", "Joint", "Draft"} and
           all(set(r) == {"id", "title"} for r in reviewer), "Replacement role did not narrow existing session")
    reviewer_contract = peer.call("GET", shop.path + "/openapi")
    verify(set(reviewer_contract["paths"]["/data/listings"]) == {"get"} and
           "/data/catalog" not in reviewer_contract["paths"] and
           set(reviewer_contract["components"]["schemas"]["listings"]["properties"]) == {"id", "title"},
           "Replacement role did not narrow OpenAPI")
    denied(peer, "PATCH", seeded["A"], {"title": "after change"})
    denied(peer, "GET", listing + "?fields=seller_note", statuses=(400, 403))
    denied(peer, "GET", catalog, statuses=(403, 404))
    cursor_status = denied(peer, "POST", query_path, {**cursor_query, "cursor": cursor}, statuses=(400, 403))
    changed_replay = denied(peer, "POST", listing, body, headers=headers, statuses=(403, 409))
    assigned(shop.editor, "DELETE", endpoint, alice, None)
    assigned(shop.editor, "DELETE", endpoint, alice, None)
    assigned(shop.editor, "GET", endpoint, alice, None)
    empty_contract(peer)
    revoked = denied(peer, "GET", listing, statuses=(403, 404))
    replay = denied(peer, "POST", listing, body, headers=headers, statuses=(403, 404, 409))
    verify([r["title"] for r in second.call("GET", listing)] == ["B"], "Another account lost access on revocation")
    verify(third.call("GET", neighbour.data("listings")) == [], "Cross-project access changed after revoke")
    verify(len(shop.editor.call("GET", listing)) == 5, "A denied or replayed write changed the inventory")
    audit = [entry["event"] for entry in shop.editor.call("GET", shop.path + "/audit")]
    counts = {verb: sum(e.startswith("account_role." + verb + " ") for e in audit)
              for verb in ("assigned", "revoked")}
    verify(counts == {"assigned": 3, "revoked": 1}, "Repeated membership operations duplicated or omitted audit records")
    report["observed"] = {"unassigned_listing_http": before, "foreign_account_grant_http": foreign_management,
                          "unknown_role_http": bad, "receipt_outside_filter_http": moved_outside_filter, "receipt_other_owner_http": moved_to_other_owner,
                          "seller_rows": len(visible), "reviewer_rows": len(reviewer),
                          "owned_join": joins["A"], "foreign_join": joins["Joint"], "market_inventory_rows": 5,
                          "old_cursor_after_role_change_http": cursor_status, "write_replay_after_role_change_http": changed_replay,
                          "listing_after_revoke_http": revoked, "write_replay_after_revoke_http": replay,
                          "audit_changes": counts, "unassigned_schema_empty": True, "revoked_schema_empty": True,
                          "sibling_session_available": True, "other_project_session_available": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True, help="Linux core executable for this machine")
    comparison = parser.add_mutually_exclusive_group()
    comparison.add_argument("--previous-core", type=executable, help="Keep a previous binary serving its legacy project during upgrade")
    comparison.add_argument("--baseline", action="store_true", help="Check the previous core's owner-only session behavior")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = run(args.core, args.baseline, args.previous_core)
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
