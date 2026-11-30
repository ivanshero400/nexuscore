#!/usr/bin/env python3
"""Wait for a real tenant database hour boundary and verify recovered SMS admission over HTTP."""

import argparse
from datetime import datetime, timezone
from functools import partial
import json
import math
from pathlib import Path
import signal
import time

from recovery import ROOT, approved_source_keys, cmd
from recovery_trust import require
from run_queue_recovery import executable, interrupt
from run_restored_passwords import Bookstore
from run_restored_sessions import run_private_restore
from run_restored_sms import LIMIT, clock, counts, cutoff, read_receipt, send_and_sign_in, sql, start, utc


class OutsideWindow(Exception):
    """This invocation would exceed the operator's budget for a real UTC transition."""


def runtime_state(api, tenant, canonical):
    # Connect as the actual API role. SET ROLE on an administrator session does
    # not apply role-in-database defaults. Local fixture sockets accept the tenant login.
    role = "nr_" + tenant.id
    bucket = "date_trunc('hour',now(),'UTC')" if canonical else "date_trunc('hour',now())"
    result = cmd(["docker", "exec", "-i", "--user", "postgres", api.database_container,
                  "psql", "-XqAtw", "-h", "/var/run/postgresql", "-U", role, "-d", "nx_" + tenant.id,
                  "-v", "ON_ERROR_STOP=1"], data=f"""
        SELECT current_user, current_setting('TimeZone'), extract(timezone FROM now())::integer,
               extract(epoch FROM {bucket})::bigint, extract(epoch FROM now()),
               (SELECT messages FROM nexus.auth_phone_usage WHERE hour={bucket});
    """.encode())
    user, zone, offset, hour, now, usage = result.stdout.decode().strip().split("|")
    require(user == role, "The disposable database connection did not use the API runtime role")
    return zone, int(offset), int(hour), float(now), int(usage) if usage else None


def state_in_hour(api, tenant, zone, offset, hour, canonical):
    actual_zone, actual_offset, current_hour, now, usage = runtime_state(api, tenant, canonical)
    require((actual_zone, actual_offset, current_hour) == (zone, offset, hour),
            "Unexpected database hour or runtime timezone in the real rollover drill")
    return now, usage


def scenario(source, admin, backup, restore, *, deadline, canonical, wait_seconds):
    projects = {name: Bookstore.create(source, admin, "SMS-rollover-" + name) for name in ("shop", "neighbor")}
    shop, neighbor = projects.values()
    _, now = clock(source, shop)
    if canonical:
        boundary = (int(now) // 3600 + 1) * 3600
        seconds = math.ceil(boundary - now)
        if not 65 <= seconds <= wait_seconds:
            raise OutsideWindow(f"Next UTC hour is {seconds}s away. Setup needs at least 65s and "
                                f"--wait-seconds allows {wait_seconds}s.")
        # A non-integral offset makes the local session hour visibly different
        # from the UTC accounting hour in both source and recovery sockets.
        zone, offset = "Asia/Kathmandu", 20700
    else:
        boundary = math.ceil((now + 65) / 60) * 60
        while boundary % 3600 == 0:
            time.sleep(min(30, max(0.1, boundary - (now + 65) + 0.1)))
            _, now = clock(source, shop)
            boundary = math.ceil((now + 65) / 60) * 60
        west = boundary % 3600
        zone, offset = f"NXR0:{west // 60:02}", -west
    previous_hour = boundary - 3600
    for tenant in projects.values():
        sql(source, tenant, f"""ALTER ROLE nr_{tenant.id} IN DATABASE nx_{tenant.id} SET timezone TO '{zone}';""")
        state_in_hour(source, tenant, zone, offset, previous_hour, canonical)
    source.enable_sms({tenant.id: LIMIT for tenant in projects.values()})
    before = send_and_sign_in(source, shop)
    receipt = source.call("POST", shop.path + "/data/receipts", before["access_token"], {"title": "Hour-boundary receipt"})
    require(state_in_hour(source, shop, zone, offset, previous_hour, canonical)[1] == 1,
            "The API did not charge its configured runtime hour")
    require(state_in_hour(source, neighbor, zone, offset, previous_hour, canonical)[1] is None,
            "Neighbor unexpectedly used SMS before the backup")
    source.call("PATCH", neighbor.path, admin, {"status": "archived"})
    backup()
    source.call("PATCH", neighbor.path, admin, {"status": "active"})
    require(send_and_sign_in(source, shop)["user"] == before["user"], "Source shopper changed after the backup")
    for _ in range(LIMIT):
        send_and_sign_in(source, neighbor)
    approved = []
    for tenant in projects.values():
        require(start(source, tenant)[0] == 429, "Source exceeded its configured SMS cap")
        require(state_in_hour(source, tenant, zone, offset, previous_hour, canonical)[1] == LIMIT,
                "Source HTTP sends used an unexpected database bucket")
        approved.extend(approved_source_keys(source, tenant.path, tenant.editor, "editor"))
    source_counts = counts(source, projects)
    require(all(counter == {"sends": LIMIT, "checks": LIMIT} for counter in source_counts.values()),
            "Source provider counts disagree with the cap")

    recovered = restore(approved)
    require({item["id"]: item["status"] for item in recovered.call("GET", "/v1/projects", admin)} ==
            {shop.id: "active", neighbor.id: "archived"}, "Unexpected restored project states")
    recovered.call("PATCH", neighbor.path, admin, {"status": "active"})
    cutoffs = {label: cutoff(recovered, tenant) for label, tenant in projects.items()}
    require(len(set(cutoffs.values())) == 1 and cutoffs["shop"] is not None and previous_hour <= cutoffs["shop"] < boundary,
            "The common restore cutoff did not precede the selected runtime hour boundary")
    denials = {}
    for label, tenant in projects.items():
        moment, historical_usage = state_in_hour(recovered, tenant, zone, offset, previous_hour, canonical)
        require(historical_usage == (1 if tenant is shop else None), "Restore changed historical SMS charges")
        require(start(recovered, tenant)[0] == 429, "Recovered service sent SMS before real rollover")
        after, usage = state_in_hour(recovered, tenant, zone, offset, previous_hour, canonical)
        require(usage == historical_usage, "A denied SMS changed historical usage")
        denials[label] = {"http": 429, "before_utc": utc(moment), "after_utc": utc(after)}
    same_hour_counts = counts(recovered, projects)
    require(all(counter == {"sends": 0, "checks": 0} for counter in same_hour_counts.values()),
            "A same-hour denial reached the provider")

    wait_started = time.monotonic()
    while True:
        _, _, current_hour, moment, _ = runtime_state(recovered, shop, canonical)
        if current_hour >= boundary:
            break
        require(current_hour == previous_hour and time.monotonic() < deadline, "Timed out waiting for database rollover")
        time.sleep(min(10, max(0.05, boundary - moment + 0.05)))
    waited = time.monotonic() - wait_started
    require(current_hour == boundary and moment >= boundary, "Database skipped the selected runtime hour")
    after_boundary = {}
    for label, tenant in projects.items():
        initial, used = state_in_hour(recovered, tenant, zone, offset, boundary, canonical)
        require(used is None, "New runtime hour already had a recorded send")
        for _ in range(LIMIT):
            signed_in = send_and_sign_in(recovered, tenant)
            if tenant is shop:
                require(signed_in["user"] == before["user"], "Fresh verification lost the original shopper identity")
                read_receipt(recovered, shop, signed_in, receipt)
        require(start(recovered, tenant)[0] == 429, "A third post-rollover SMS reached the new quota")
        last, used = state_in_hour(recovered, tenant, zone, offset, boundary, canonical)
        require(used == LIMIT and cutoff(recovered, tenant) == cutoffs[label],
                "Unexpected post-rollover accounting or changed restore cutoff")
        after_boundary[label] = {"http": [200, 200, 429], "before_utc": utc(initial), "after_utc": utc(last),
                                 "runtime_hour_messages": used}
    after_counts = counts(recovered, projects)
    require(all(counter == {"sends": LIMIT, "checks": LIMIT} for counter in after_counts.values()),
            "Post-rollover verification provider counts disagree with local billing")
    require(counts(source, projects) == source_counts, "Recovered sends affected the source")
    read_receipt(source, shop, before, receipt)
    return {"result": "passed", "mode": "real_database_hour_rollover", "hourly_cap": LIMIT,
            "quota_clock": "UTC" if canonical else "legacy session local time",
            "runtime_role_zone": zone, "utc_offset_seconds": offset, "runtime_role_zone_survived_dump": True,
            "setup_db_time_utc": utc(now), "previous_runtime_hour_start_utc": utc(previous_hour),
            "restore_cutoff_utc": utc(cutoffs["shop"]), "actual_next_hour_start_utc": utc(boundary),
            "first_observed_new_db_hour_utc": utc(moment), "real_wait_seconds": round(waited, 3),
            "same_hour_requests": denials, "new_hour_requests": after_boundary,
            "source_gateway": source_counts, "recovered_gateway_before_boundary": same_hour_counts,
            "recovered_gateway_after_boundary": after_counts, "cutoff_unchanged_across_rollover": True,
            "original_phone_account_and_receipt": True,
            "method": "Configured only runtime role timezones before backup, then waited for the database clock. Quota and cutoff rows were read only by the test."}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--source-core", type=executable)
    parser.add_argument("--ops-dir", type=Path, default=ROOT / "ops")
    parser.add_argument("--go", default="go")
    parser.add_argument("--wait-seconds", type=int, default=180,
                        help="Maximum wait for a real UTC boundary (default 180, use 3600 for a full hour).")
    parser.add_argument("--legacy-hours", action="store_true",
                        help="Use previous core and operator scripts to replay the historical local-time quota test.")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not 65 <= args.wait_seconds <= 3600:
        parser.error("--wait-seconds must be between 65 and 3600")
    signal.signal(signal.SIGTERM, interrupt)
    started = time.monotonic()

    def timeout(_signum, _frame):
        raise TimeoutError("The bounded real-hour restore drill timed out")

    signal.signal(signal.SIGALRM, timeout)
    budget = 210 if args.legacy_hours else args.wait_seconds + 130
    signal.setitimer(signal.ITIMER_REAL, budget)
    try:
        result = run_private_restore(args.core, args.ops_dir.resolve(), args.go,
                                     partial(scenario, deadline=started + budget - 5,
                                             canonical=not args.legacy_hours, wait_seconds=args.wait_seconds),
                                     args.source_core, sms_gateway=True)
    except OutsideWindow as exc:
        result = {"result": "skipped", "reason": str(exc), "observed_utc": datetime.now(timezone.utc).isoformat()}
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    elapsed = time.monotonic() - started
    require(elapsed < budget + 20, "End-to-end runtime exceeded the verification time budget")
    result["elapsed_seconds_including_cleanup"] = round(elapsed, 3)
    report = json.dumps(result, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
    if result["result"] == "skipped":
        raise SystemExit(77)
