"""Check quotes from two frozen bookstores on each replica during a signed update."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import threading
import time

from function_rollout_traffic import summarize
from load import percentiles
from local_client import Api
from releases import verify


PRIMARY_BEFORE = "require(arg0 > 0, require(arg1 > 0, arg0 * arg1 - choose(arg1 >= 3, arg0 * arg1 / 10, 0)))"
PRIMARY_AFTER = "require(arg0 > 0, require(arg1 > 0, arg0 * arg1 - choose(arg1 >= 2, arg0 * arg1 / 5, 0)))"
NEIGHBOR = "require(arg0 > 0, require(arg1 > 0, arg0 * arg1 + 35))"
# (unit price in minor units, quantity), including both discount thresholds.
QUOTE_CASES = ((299, 1), (299, 2), (299, 3), (1299, 5), (50, 2), (2100, 3))


def expected_price(store, phase, unit_price, quantity):
    """Calculate the customer's total with an independent integer pricing oracle."""
    if unit_price <= 0 or quantity <= 0 or phase not in ("before", "after"):
        raise ValueError("Invalid pricing inputs or phase")
    subtotal = unit_price * quantity
    if store == "neighbor":
        return subtotal + 35
    if store != "primary":
        raise ValueError("Unknown bookstore")
    threshold, percent = (3, 10) if phase == "before" else (2, 20)
    discount = subtotal * percent // 100 if quantity >= threshold else 0
    return subtotal - discount


def observe(base, store, endpoint, ready, acknowledged, stop):
    path, token, old_version = endpoint
    versions = {str(old_version): "before"}
    if store == "primary":
        versions[str(old_version + 1)] = "after"
    samples = []
    post_ack = 0
    with closing(Api(base, token)) as api:
        while not stop.is_set() and post_ack < 12:
            verify(len(samples) < 256, "Signed pricing change did not finish within the observation window")
            price, quantity = QUOTE_CASES[len(samples) % len(QUOTE_CASES)]
            after = acknowledged.is_set()
            sent = time.monotonic_ns()
            status, raw, headers = api.raw_with_headers("POST", path, {"args": [str(price), str(quantity)]})
            received = time.monotonic_ns()
            verify(status == 200, f"Ordinary {store} price request returned HTTP {status}")
            header = headers.get("Nexus-Definition-Version")
            verify(header in versions, f"Unexpected definition version in {store} quote")
            amount = expected_price(store, versions[header], price, quantity)
            verify(json.loads(raw) == {"result": str(amount)},
                   f"{store} version {header} quoted the wrong total for {quantity} books at {price}")
            samples.append((sent, received, int(header)))
            if len(samples) == 8:
                ready.set()
            if after:
                post_ack += 1
    return samples


def run_book_price_traffic(origins, stores, apply_release):
    """Call apply_release() under traffic; it must validate the release and return its revision.

    Supply origins (replica A, replica B) and {store: (quote_path, scoped_token, version)}
    for the primary and neighbor stores.
    """
    verify(len(origins) == 2 and len(set(origins)) == 2 and set(stores) == {"primary", "neighbor"},
           "Pricing rollout requires two different replicas and both bookstores")
    acknowledged, stop = threading.Event(), threading.Event()
    lanes = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        try:
            for replica, base in zip(("A", "B"), origins):
                for store, endpoint in stores.items():
                    ready = threading.Event()
                    future = pool.submit(observe, base, store, endpoint, ready, acknowledged, stop)
                    lanes[replica, store] = (ready, future)
            deadline = time.monotonic() + 12
            for ready, future in lanes.values():
                if not ready.wait(max(0, deadline - time.monotonic())):
                    if future.done():
                        future.result()
                    raise AssertionError("A pricing client did not complete warm-up before release")
            dispatch = time.monotonic_ns()
            new_version = apply_release()
            ack = time.monotonic_ns()
            verify(new_version == stores["primary"][2] + 1, "Signed release returned an unexpected revision")
            acknowledged.set()
            observations = {label: future.result(timeout=20) for label, (_, future) in lanes.items()}
        finally:
            stop.set()

    timings, by_replica = [], {"A": {}, "B": {}}
    for (replica, store), samples in observations.items():
        old = stores[store][2]
        final = new_version if store == "primary" else old
        counts = summarize(samples, dispatch, ack, old, final)
        if store == "neighbor":
            counts["overlap_stable"] = counts.pop("overlap_old") + counts.pop("overlap_new")
        by_replica[replica][store] = {"successful_calls": len(samples), "from_version": old, "to_version": final,
                                     **counts}
        timings.extend((end - start) / 1e9 for start, end, _ in samples)
    return {"replicas": by_replica, "successful_calls": len(timings), "http_errors": 0,
            "release_ack_ms": round((ack - dispatch) / 1e6, 3), "successful_call_latency_ms": percentiles(timings),
            "quote_cases": [{"unit_price_minor": price, "quantity": quantity,
                             "primary_before": expected_price("primary", "before", price, quantity),
                             "primary_after": expected_price("primary", "after", price, quantity),
                             "neighbor": expected_price("neighbor", "before", price, quantity)}
                            for price, quantity in QUOTE_CASES]}
