#!/usr/bin/env python3
"""Race two real core versions for one SMS slot on the same live PostgreSQL installation."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import signal
from threading import Barrier
import time

from recovery import ROOT
from recovery_trust import require
from run_queue_recovery import executable, interrupt
from run_restored_passwords import Bookstore
from run_restored_sessions import run_private_restore
from run_restored_sms import (HourChanged, LIMIT, NUMBER, check_hour, clock, counts, cutoff, read_receipt,
                              send_and_sign_in, sign_in, start, used, utc)


def exercise(old, candidate_start, projects, hour):
    shop, neighbor = projects.values()
    zero = {"sends": 0, "checks": 0}
    require(all(used(old, tenant) is None and cutoff(old, tenant) is None for tenant in projects.values()),
            "Expected a clean ordinary installation")
    original = send_and_sign_in(old, shop)
    receipt = old.call("POST", shop.path + "/data/receipts", original["access_token"], {"title": "Original SMS order"})
    read_receipt(old, shop, original, receipt)
    require(counts(old, projects) == {"shop": {"sends": 1, "checks": 1}, "neighbor": zero},
            "Old replica did not spend exactly one primary slot")
    status, pending = start(old, neighbor)
    require(status == 200, "Old replica did not create the neighbor challenge")
    current = candidate_start()
    require(current.database_container == old.database_container, "The peers must use the same ordinary database")
    require(all(cutoff(current, tenant) is None and used(current, tenant) == 1 for tenant in projects.values()),
            "Upgrade changed existing quota usage or installed a recovery cutoff")
    require(all(current.call("GET", tenant.path + "/schema", tenant.editor) == tenant.schema for tenant in projects.values()),
            "A frozen definition changed on upgrade")
    require(current.call("GET", shop.path + "/auth/me", original["access_token"]) == original["user"],
            "Upgraded replica did not retain the original SMS session")
    read_receipt(current, shop, original, receipt)
    before = counts(current, projects)
    require(before == counts(old, projects) == {"shop": {"sends": 1, "checks": 1}, "neighbor": {"sends": 1, "checks": 0}},
            "API replicas did not share the expected provider ledger")

    gate = Barrier(2, timeout=12)
    def contender(api, phone):
        gate.wait()
        return start(api, shop, phone)

    # Distinct phones avoid serializing the two requests on the per-phone lock.
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = {"previous": pool.submit(contender, old, NUMBER),
                    "current": pool.submit(contender, current, "+12025550124")}
        outcomes = {label: future.result(timeout=20) for label, future in attempts.items()}
    statuses = {label: result[0] for label, result in outcomes.items()}
    require(sorted(statuses.values()) == [200, 429], "Mixed replicas did not agree on the last quota slot")
    winner = next(label for label, status in statuses.items() if status == 200)
    admitted = outcomes[winner][1]
    require(all(start(api, shop)[0] == 429 for api in (old, current)), "Primary quota was exceeded after the race")
    after = counts(current, projects)
    require(after == counts(old, projects) == {"shop": {"sends": 2, "checks": 1}, "neighbor": before["neighbor"]},
            "Provider did not receive exactly one send for the mixed-version race")
    renewed = sign_in(current, shop, admitted)
    if winner == "previous":
        require(renewed["user"] == original["user"], "Mixed-version verification changed the original buyer")
        read_receipt(current, shop, renewed, receipt)
    else:
        require(renewed["user"] != original["user"] and
                current.call("GET", shop.path + "/data/receipts", renewed["access_token"]) == [],
                "A different phone inherited the first buyer's private data")
    read_receipt(current, shop, original, receipt)

    adjacent = sign_in(current, neighbor, pending)
    require(adjacent["user"]["id"] != original["user"]["id"], "The same number acquired a neighboring identity")
    current.call("GET", shop.path + "/data/receipts/" + receipt["id"], adjacent["access_token"], expected=401)
    status, challenge = start(current, neighbor)
    require(status == 200, "Primary accounting affected the neighbor's independent final slot")
    require(sign_in(old, neighbor, challenge)["user"] == adjacent["user"], "Old verifier changed the neighbor identity")
    require(start(old, neighbor)[0] == 429, "The neighbor quota was exceeded")
    final = counts(current, projects)
    require(final == counts(old, projects) and all(value == {"sends": LIMIT, "checks": LIMIT} for value in final.values()),
            "Final provider ledger differed from actual admissions and verifications")
    for tenant in projects.values():
        require(used(current, tenant) == LIMIT and cutoff(current, tenant) is None, "Live quota state differs")
    completed = check_hour(old, shop, hour)
    return {"result": "passed", "mode": "ordinary_mixed_version_upgrade", "db_hour_start_utc": utc(hour),
            "completed_utc": completed, "hourly_cap_per_project": LIMIT, "race_http_by_core": statuses,
            "race_distinct_phone_numbers": 2,
            "gateway_before_race": before, "gateway_after_race": after, "gateway_final": final,
            "additional_primary_requests_http": [429, 429], "recovery_cutoff_installed": False,
            "original_session_and_private_receipt_preserved": True, "neighbor_session_in_primary_http": 401,
            "old_issued_challenge_redeemed_by_current": True, "current_issued_challenge_redeemed_by_old": True,
            "provider_topology": "One private TLS recorder shared by both cores on the same isolated network."}


def scenario(old, admin, candidate_start):
    projects = {name: Bookstore.create(old, admin, "live-SMS-" + name) for name in ("shop", "neighbor")}
    old.enable_sms({tenant.id: LIMIT for tenant in projects.values()})
    shop = projects["shop"]
    hour, now = clock(old, shop)
    while hour + 3600 - now < 60:
        time.sleep(min(20, hour + 3600 - now + 0.2))
        hour, now = clock(old, shop)
    try:
        return exercise(old, candidate_start, projects, hour)
    except AssertionError:
        check_hour(old, shop, hour)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--previous-core", type=executable, required=True)
    parser.add_argument("--go", default="go")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    for attempt in range(2):
        try:
            result = run_private_restore(args.core, ROOT / "ops", args.go, scenario, args.previous_core,
                                         sms_gateway=True, live_upgrade=True)
            break
        except HourChanged:
            if attempt:
                raise
    report = json.dumps(result, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
