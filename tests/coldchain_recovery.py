"""Recover a dispatch whose committed response was lost, using a private native API fixture."""

from contextlib import closing
import signal
from uuid import UUID, uuid4

from local_client import Api
from lost_response import drop_committed_response
from releases import verify


def run_recovery(fixture, project, ops_token):
    if project.base != fixture.base:
        raise ValueError("Recovery requires the project from this private database fixture")
    lot = project.editor.call("POST", project.data("lots"), {"available": 4, "cleared": True})["id"]
    lane = project.editor.call("POST", project.data("lanes"), {"slots": 3, "refrigerated": True})["id"]
    account = project.editor.call("POST", project.data("accounts"), {"credit_cents": 25000, "enabled": True})["id"]
    ref = "recovery-" + uuid4().hex
    order_input = {"state": "ready", "lot_id": lot, "lane_id": lane, "account_id": account,
                   "request_ref": ref, "inspection_required": True}
    order = project.editor.call("POST", project.data("orders"), order_input)["id"]
    request = {"order": order, "lot": lot, "lane": lane, "account": account, "seal": ref, "inspect": True}
    route = project.path + "/operations/dispatch"
    key = uuid4().hex
    issuing_base, issuing_process = fixture.start_replica()
    committed = drop_committed_response(issuing_base, ops_token, route, request, key)
    issuing_process.kill()
    verify(issuing_process.wait(timeout=5) == -signal.SIGKILL, "Issuing API did not stop after the lost reply")

    recovered_base, _ = fixture.start_replica()
    with closing(Api(recovered_base, ops_token)) as ops, closing(Api(recovered_base, project.editor.token)) as editor:
        headers = {"Idempotency-Key": key}
        replay = ops.call("POST", route, request, headers=headers, expect=(200,))
        verify(replay == committed, "Recovery changed the committed dispatch receipt")
        steps = replay["steps"]
        reused = {"claim": order, "stock": lot, "capacity": lane, "debit": account}
        inserted = {"shipment", "charge", "manifest", "inspection", "seal"}
        verify(set(steps) == inserted | reused.keys() and all(steps[k] == v for k, v in reused.items()),
               "Recovery receipt has unexpected steps or points to another order's inputs")
        verify(all(str(UUID(value)) == value for value in steps.values()) and len(set(steps.values())) == len(steps),
               "Recovery receipt contains invalid or repeated row identifiers")
        changed = ops.call("POST", route, {**request, "seal": ref + "-changed"}, headers=headers, expect=(409,))
        verify(changed["error"]["code"] == "idempotency_conflict", "Changed input did not produce a key conflict")

        balances = {}
        for resource, row_id, field, expected in (("lots", lot, "available", 3), ("lanes", lane, "slots", 2),
                                                   ("accounts", account, "credit_cents", 17500)):
            row = editor.call("GET", project.data(resource, row_id))
            verify(row["id"] == row_id and row[field] == expected, f"Recovery changed the balance for {resource}")
            balances[field] = row[field]
        order_after = editor.call("GET", project.data("orders", order))
        verify(all(order_after[k] == v for k, v in {**order_input, "id": order, "state": "booked"}.items()),
               "Recovery changed the booked order or its references")

        shipment = steps["shipment"]
        outputs = (
            ("shipments", "shipment", "order_id", order, {"state": "booked"}),
            ("ledger", "charge", "shipment_id", shipment, {"amount_cents": 7500}),
            ("manifests", "manifest", "shipment_id", shipment, {"lane_id": lane}),
            ("inspections", "inspection", "shipment_id", shipment, {}),
            ("seals", "seal", "shipment_id", shipment, {"code": ref}),
        )
        counts = {}
        for resource, step, relation, target, fields in outputs:
            expected = {"id": steps[step], relation: target, **fields}
            # Two rows are enough to distinguish the expected singleton from a duplicate.
            path = project.data(resource, limit=2, fields=",".join(expected), **{"filter." + relation: target})
            rows = editor.call("GET", path)
            verify(rows == [expected], f"Recovery changed the count, identifier or contents of {resource}")
            counts[resource] = len(rows)
    return {"upstream_committed": True, "downstream_reply_lost": True, "issuing_api_exit_signal": "SIGKILL",
            "recovered_on_new_api": True, "identical_replay": True, "step_ids": steps, "order_state": order_after["state"],
            "balances": balances, "related_row_counts": counts, "charge_cents": 7500,
            "changed_input_http": 409, "changed_input_code": changed["error"]["code"]}
