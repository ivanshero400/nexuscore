"""Reconcile two dispatch races on an exclusively used, disposable cold-chain project."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from secrets import token_hex
from threading import Barrier
from uuid import UUID

from local_client import Api, local_address


TABLES = ("lots", "lanes", "accounts", "orders", "shipments", "ledger", "manifests", "seals", "inspections")
FEE = 7500


def check(value, message):
    if not value:
        raise AssertionError(message)


def snapshot(project, client):
    """Fetch complete tables in stable ID order, including any pre-existing records."""
    state = {}
    for table in TABLES:
        rows = {}
        while True:
            page = client.call("GET", project.data(table, sort="id", limit=100, offset=len(rows)))
            for row in page:
                check(row["id"] not in rows, f"{table}: repeated record during reconciliation")
                rows[row["id"]] = row
            if len(page) < 100:
                break
        state[table] = rows
    return state


def seed(project, state, prefix, count, slots):
    def insert(table, fields):
        row = project.editor.call("POST", project.data(table), fields)
        row_id = row["id"]
        check(row_id not in state[table] and row == {"id": row_id, **fields}, f"{table}: invalid seed response")
        state[table][row_id] = row
        return row_id

    lot = insert("lots", {"available": count + 1, "cleared": True})
    lane = insert("lanes", {"slots": slots, "refrigerated": True})
    account = insert("accounts", {"credit_cents": FEE * (count + 1), "enabled": True})
    bodies = []
    for index in range(count):
        ref = f"{prefix}-{index}"
        inspect = index % 2 == 0
        order = insert("orders", {"state": "ready", "lot_id": lot, "lane_id": lane, "account_id": account,
                                  "request_ref": ref, "inspection_required": inspect})
        bodies.append({"order": order, "lot": lot, "lane": lane, "account": account, "seal": ref, "inspect": inspect})
    return bodies


def race(origins, token, route, attempts):
    gate = Barrier(len(attempts), timeout=15)

    def invoke(index, attempt):
        body, key = attempt
        with closing(Api(origins[index % 2], token)) as client:
            # Warm a separate HTTP connection for every caller before releasing the group.
            client.call("GET", "/healthz")
            gate.wait()
            status, content = client.raw("POST", route, body, {"Idempotency-Key": key})
            return status, json.loads(content)

    with ThreadPoolExecutor(max_workers=len(attempts)) as pool:
        return list(pool.map(invoke, range(len(attempts)), attempts))


def record_dispatch(state, body, receipt):
    steps = receipt["steps"]
    updates = {"claim": body["order"], "stock": body["lot"], "capacity": body["lane"], "debit": body["account"]}
    shipment = steps["shipment"]
    inserts = {
        "shipment": ("shipments", {"order_id": body["order"], "state": "booked"}),
        "charge": ("ledger", {"shipment_id": shipment, "amount_cents": FEE}),
        "manifest": ("manifests", {"shipment_id": shipment, "lane_id": body["lane"]}),
        "seal": ("seals", {"shipment_id": shipment, "code": body["seal"]}),
    }
    if body["inspect"]:
        inserts["inspection"] = ("inspections", {"shipment_id": shipment})
    check(set(receipt) == {"steps"} and steps.keys() == updates.keys() | inserts.keys(),
          "Dispatch receipt has the wrong set of steps")
    check(all(steps[name] == value for name, value in updates.items()), "Dispatch receipt points to wrong inputs")
    for step, (table, fields) in inserts.items():
        row_id = steps[step]
        check(str(UUID(row_id)) == row_id and row_id not in state[table], f"{table}: invalid or reused receipt ID")
        state[table][row_id] = {"id": row_id, **fields}
    state["orders"][body["order"]]["state"] = "booked"
    state["lots"][body["lot"]]["available"] -= 1
    state["lanes"][body["lane"]]["slots"] -= 1
    state["accounts"][body["account"]]["credit_cents"] -= FEE


def reconcile(project, origins, expected):
    for index, base in enumerate(origins, 1):
        with closing(Api(base, project.editor.token)) as reader:
            actual = snapshot(project, reader)
        for table in TABLES:
            check(expected[table] == actual[table], f"Replica {index}: {table} differs from dispatch receipts")


def competing_seals(project, origins, token, state, prefix):
    """Two otherwise independent shipments compete at the last insert only."""
    bodies = []
    for side in ("a", "b"):
        order, = seed(project, state, prefix + side, count=1, slots=1)
        bodies.append({**order, "seal": prefix + "-shared"})
    route = project.path + "/operations/dispatch"
    attempts = [(body, prefix + str(i)) for i, body in enumerate(bodies)]
    results = race(origins, token, route, attempts)
    check(sorted(status for status, _ in results) == [200, 409], "Duplicate seal must have exactly one winner")
    winner = next(i for i, (status, _) in enumerate(results) if status == 200)
    loser = 1 - winner
    check(results[loser][1]["error"]["code"] == "constraint_conflict", "Expected seal uniqueness rejection")
    record_dispatch(state, bodies[winner], results[winner][1])
    reconcile(project, origins, state)
    corrected = {**bodies[loser], "seal": prefix + "-replacement"}
    with closing(Api(origins[loser], token)) as client:
        receipt = client.call("POST", route, corrected, headers={"Idempotency-Key": attempts[loser][1]})
    record_dispatch(state, corrected, receipt)
    reconcile(project, origins, state)
    return {"independent_orders": 2, "committed_with_contested_seal": 1, "last_step_conflicts": 1,
            "losing_order_uncharged_before_correction": True, "replacement_seal_committed": True}


def run_contention(project, secondary_base, ops_token):
    """Use one operation-scoped bearer on two replicas sharing the supplied project's database."""
    origins = (project.base, secondary_base)
    check(local_address(origins[0]) != local_address(origins[1]), "Two distinct API replicas are required")
    state = snapshot(project, project.editor)
    route = project.path + "/operations/dispatch"
    run_id = "race-" + token_hex(8)
    bodies = seed(project, state, run_id, count=32, slots=7)
    outcomes = race(origins, ops_token, route, [(body, body["seal"]) for body in bodies])
    winners = 0
    denied = 0
    per_replica = [0, 0]
    for index, (body, (status, reply)) in enumerate(zip(bodies, outcomes, strict=True)):
        if status == 200:
            record_dispatch(state, body, reply)
            winners += 1
            per_replica[index % 2] += 1
        else:
            code = reply.get("error", {}).get("code")
            check((status, code) == (409, "condition_failed") and "steps" not in reply,
                  f"Rejected dispatch returned {status} {code}")
            denied += 1
    check((winners, denied) == (7, 25), f"Seven slots produced {winners} successes and {denied} conflicts")
    reconcile(project, origins, state)

    replay_body, = seed(project, state, run_id + "-replay", count=1, slots=1)
    group = [(replay_body, run_id + "-shared")] * 16
    replayed = race(origins, ops_token, route, group)
    receipt = replayed[0][1]
    check(all(status == 200 and result == receipt for status, result in replayed),
          "Concurrent retries did not return the same successful receipt")
    record_dispatch(state, replay_body, receipt)
    reconcile(project, origins, state)
    seal_race = competing_seals(project, origins, ops_token, state, run_id + "-seal")
    return {
        "competing_seals": seal_race,
        "distinct_orders": {"requests": len(outcomes), "booked": winners, "condition_failed": denied,
                            "ready": len(bodies) - winners, "booked_by_replica": per_replica,
                            "remaining_slots": state["lanes"][bodies[0]["lane"]]["slots"],
                            "remaining_stock": state["lots"][bodies[0]["lot"]]["available"],
                            "debited_cents": winners * FEE},
        "same_key": {"requests": len(replayed), "identical_receipts": len(replayed),
                     "booked": 1, "debited_cents": FEE},
        "tables_reconciled_per_replica": len(TABLES), "replicas_checked_after_each_race": len(origins),
    }
