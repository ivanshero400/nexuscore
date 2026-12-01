"""Transactional cold-chain acceptance cases, checked with an independent resource reader."""
from contextlib import closing
from itertools import count

from coldchain_contention import TABLES, record_dispatch, snapshot
from local_client import Project
from releases import verify


def failure(client, method, path, body, status, code, key=None):
    headers = {"Idempotency-Key": key} if key else {}
    error = client.call(method, path, body, expect=(status,), headers=headers)["error"]
    verify(error["code"] == code, f"Expected {code}, got {error['code']}")
    return {"http": status, "code": code}


def scenarios(project, dispatch, spec, fixture):
    path = project.path + "/operations/dispatch"
    verify(set(TABLES) == {r["name"] for r in spec["resources"]}, "New resource lacks a state check")
    serial = count(1)
    refused = {}

    def add(table, **fields):
        return project.editor.call("POST", project.data(table), fields)["id"]

    def seed(*, cleared=True, stock=4, refrigerated=True, slots=3, enabled=True,
             credit=20000, inspect=True):
        sequence = next(serial)
        lot = add("lots", cleared=cleared, available=stock)
        lane = add("lanes", refrigerated=refrigerated, slots=slots)
        account = add("accounts", enabled=enabled, credit_cents=credit)
        order = add("orders", request_ref=f"functional-{sequence}", state="ready", lot_id=lot,
                    account_id=account, lane_id=lane, inspection_required=inspect)
        return {"order": order, "lot": lot, "lane": lane, "account": account,
                "seal": f"functional-seal-{sequence}", "inspect": inspect}

    def reject(label, body, expected="condition_failed", status=409):
        before = snapshot(project, project.editor)
        result = failure(dispatch, "POST", path, body, status, expected, label)
        verify(snapshot(project, project.editor) == before, f"{label} changed business state")
        refused[label] = result

    def commit(body):
        before = snapshot(project, project.editor)
        receipt = dispatch.call("POST", path, body, headers={"Idempotency-Key": body["seal"]+"-book"})
        record_dispatch(before, body, receipt)
        verify(snapshot(project, project.editor) == before, "Committed state differs from the dispatch receipt")
        return {"steps": len(receipt["steps"]), "record_ids": receipt["steps"], "charged_cents": 7500}

    first = seed()
    inspected = commit(first)
    ordinary = commit(seed(inspect=False))
    reject("already_booked", first)
    for name, options in [
        ("uncleared_lot", {"cleared": False}), ("no_stock", {"stock": 0}),
        ("lane_not_refrigerated", {"refrigerated": False}), ("no_capacity", {"slots": 0}),
        ("account_disabled", {"enabled": False}), ("credit_one_cent_short", {"credit": 7499}),
    ]:
        reject(name, seed(**options))
    candidate = seed()
    for field in ("account", "lot", "lane"):
        reject("wrong_"+field, {**candidate, field: first[field]})
    reject("required_inspection_omitted", {**candidate, "inspect": False})
    reject("unrecognized_client_price", {**candidate, "fee": 1}, "invalid_input", 400)
    reject("duplicate_seal_at_last_step", {**candidate, "seal": first["seal"]}, "constraint_conflict")
    corrected = commit(candidate)

    with closing(project.issue("reader")) as read:
        denial = failure(read, "POST", path, seed(), 403, "forbidden")
    direct_write = failure(dispatch, "PATCH", project.data("accounts", candidate["account"]),
                           {"credit_cents": 1}, 403, "forbidden")
    neighbor = Project(fixture.base, fixture.admin, "coldchain-neighbor")
    with closing(neighbor.editor), closing(neighbor.deploy):
        neighbor.provision(spec)
        other_before = snapshot(neighbor, neighbor.editor)
        with closing(neighbor.issue("operation:dispatch")) as peer_dispatch:
            cross = failure(peer_dispatch, "POST", path, candidate, 403, "forbidden")
        verify(snapshot(neighbor, neighbor.editor) == other_before, "Neighbor changed during project isolation check")

    return {"inspected": inspected, "without_inspection": ordinary, "corrected_after_conflict": corrected,
            "refused_with_nine_tables_unchanged": refused, "reader_dispatch": denial,
            "operation_key_direct_edit": direct_write, "neighbor_operation_key": cross}
