"""Closed-loop dispatch load with independent reads from both disposable core replicas."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from threading import Barrier, BoundedSemaphore
from time import perf_counter
from uuid import UUID, uuid4

from coldchain_contention import FEE, reconcile, record_dispatch, snapshot
from load import percentiles
from local_client import Api, local_address
from releases import verify

STAGES = ((1, 32), (8, 96), (24, 192), (16, 4096))
PER_REPLICA = 8  # Tenant database pool size in internal/store/store.go.


def insert(project, expected, resource, bodies):
    created = []
    for start in range(0, len(bodies), 48):
        group = bodies[start:start + 48]
        operations = [{"method": "POST", "resource": resource, "body": body} for body in group]
        rows = project.editor.call("POST", project.path + "/batch", {"operations": operations})
        verify(len(rows) == len(group), "Preparation batch returned an unexpected row count")
        for row, body in zip(rows, group):
            uid = row["id"]
            verify(str(UUID(uid)) == uid and uid not in expected[resource] and row == {"id": uid, **body},
                   "Preparation batch returned an unexpected row")
            expected[resource][uid] = row
            created.append(uid)
    return created


def prepare(project, expected, n, tag):
    lot, = insert(project, expected, "lots", [{"available": n, "cleared": True}])
    lane, = insert(project, expected, "lanes", [{"slots": n, "refrigerated": True}])
    account, = insert(project, expected, "accounts", [{"credit_cents": n * FEE, "enabled": True}])
    orders = insert(project, expected, "orders", [
        {"state": "ready", "lot_id": lot, "lane_id": lane, "account_id": account,
         "request_ref": f"{tag}-{i}", "inspection_required": i % 2 == 0} for i in range(n)])
    return [{"order": uid, "lot": lot, "lane": lane, "account": account,
             "seal": f"{tag}-{i}", "inspect": i % 2 == 0} for i, uid in enumerate(orders)]


def measure(project, secondary_base, token, orders, concurrency):
    origins = (project.base, secondary_base)
    slots = [BoundedSemaphore(PER_REPLICA) for _ in origins]
    gate = Barrier(concurrency + 1)
    route = project.path + "/operations/dispatch"

    def worker(index):
        results = []
        with ExitStack() as stack:
            clients = [stack.enter_context(closing(Api(base, token))) for base in origins]
            gate.wait(timeout=15)
            for i in range(index, len(orders), concurrency):
                replica = i % len(origins)
                order = orders[i]
                start = perf_counter()
                with slots[replica]:
                    acquired = perf_counter()
                    response = clients[replica].call("POST", route, order, expect=(200,),
                                                     headers={"Idempotency-Key": order["seal"]})
                    end = perf_counter()
                results.append((i, replica, response, end - start, end - acquired, end))
        return results

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(worker, i) for i in range(concurrency)]
        start = perf_counter()
        gate.wait(timeout=15)
        results = [row for future in futures for row in future.result()]
    elapsed = max(row[-1] for row in results) - start
    verify(len(results) == len(orders) and len({r[0] for r in results}) == len(orders),
           "A prepared order has no unique workflow response")
    counts = Counter(r[1] for r in results)
    return results, {"clients": concurrency, "prepared_orders": len(orders), "completed_workflows": len(results),
                     "elapsed_seconds": round(elapsed, 6), "successful_workflows_per_second": round(len(results) / elapsed, 2),
                     "latency_ms_including_client_slot_wait": percentiles([r[3] for r in results]),
                     "latency_ms_from_send": percentiles([r[4] for r in results]),
                     "http_200_by_replica": {"primary": counts[0], "secondary": counts[1]}}


def run_load(project, secondary_base, ops_token):
    """Use a quiescent disposable project and an operation:dispatch credential."""
    origins = (project.base, secondary_base)
    verify(local_address(origins[0]) != local_address(origins[1]), "Supply separate replica origins")
    tag = "load-" + uuid4().hex
    stages = []
    expected = snapshot(project, project.editor)
    with closing(Api(secondary_base, project.editor.token)) as secondary:
        verify(snapshot(project, secondary) == expected, "Replicas disagree before load")
    baseline = {name: len(rows) for name, rows in expected.items()}
    for clients, n in STAGES:
        orders = prepare(project, expected, n, f"{tag}-{clients}")
        results, metrics = measure(project, secondary_base, ops_token, orders, clients)
        for index, _, receipt, *_ in results:
            record_dispatch(expected, orders[index], receipt)
        reconcile(project, origins, expected)
        metrics.update(inventory_consumed=n, lane_slots_consumed=n, credit_debited_cents=FEE * n,
                       inspection_receipts=sum(o["inspect"] for o in orders), exact_state_verified_on_both_replicas=True)
        stages.append(metrics)
    return {"profile": "closed loop, one dispatch per order, one shared lot, lane and account per stage",
            "active_requests_cap_per_replica": PER_REPLICA, "stages": stages, "initial_rows": baseline,
            "final_rows": {name: len(rows) for name, rows in expected.items()},
            "rows_added": {name: len(rows) - baseline[name] for name, rows in expected.items()}}
