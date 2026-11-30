#!/usr/bin/env python3
"""Verify SMS hourly budgets across a logical bookstore restore with an isolated HTTPS provider."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
import json
from pathlib import Path
import signal
from threading import Barrier
import time

from recovery import ROOT, approved_source_keys, cmd
from recovery_trust import require
from run_queue_recovery import executable, interrupt
from run_restored_passwords import Bookstore
from run_restored_sessions import run_private_restore


NUMBER = "+12025550123"
LIMIT = 2


class HourChanged(Exception):
    """An actual DB clock boundary invalidated a same-hour comparison."""


def sql(api, tenant, query):
    return cmd(["docker", "exec", "-i", "--user", "postgres", api.database_container, "psql", "-XqAtw",
                "-U", "postgres", "-d", "nx_" + tenant.id, "-v", "ON_ERROR_STOP=1"],
               data=query.encode()).stdout.decode().strip()


def clock(api, tenant):
    hour, now = sql(api, tenant, """SELECT extract(epoch FROM date_trunc('hour',now()))::bigint,
                                           extract(epoch FROM now());""").split("|")
    return int(hour), float(now)


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def check_hour(api, tenant, expected):
    hour, now = clock(api, tenant)
    if expected != hour:
        raise HourChanged("Database hour changed during the logical restore drill")
    return utc(now)


def start(api, tenant, phone=NUMBER):
    status, raw = api.raw("POST", tenant.path + "/auth/phone_start", data=json.dumps({"phone": phone}).encode())
    body = json.loads(raw)
    if status == 200:
        require(set(body) == {"challenge"} and body["challenge"].startswith("np_"), "Expected one SMS challenge")
        return status, body["challenge"]
    require(status == 429 and body.get("error", {}).get("code") == "auth_rate_limited" and "challenge" not in body,
            f"Unexpected SMS admission response (HTTP {status})")
    return status, None


def sign_in(api, tenant, challenge):
    result = api.call("POST", tenant.path + "/auth/phone_finish", data={"challenge": challenge, "code": api.sms_code})
    user = api.call("GET", tenant.path + "/auth/me", result["access_token"])
    require(user == result["user"] and user.get("id"), "Approved SMS did not identify the signed-in user")
    return result


def send_and_sign_in(api, tenant):
    status, challenge = start(api, tenant)
    require(status == 200, "A permitted SMS was refused")
    return sign_in(api, tenant, challenge)


def counts(api, projects):
    return {label: api.sms_counts(tenant.id) for label, tenant in projects.items()}


def used(api, tenant):
    saved = sql(api, tenant, "SELECT messages FROM nexus.auth_phone_usage WHERE hour=date_trunc('hour',now());")
    return int(saved) if saved else None


def cutoff(api, tenant):
    saved = sql(api, tenant, """SELECT extract(epoch FROM convert_from(substring(tgargs FROM 1 FOR
        octet_length(tgargs)-1),'UTF8')::timestamptz) FROM pg_trigger
        WHERE tgrelid='nexus.auth_phone_usage'::regclass AND tgname='guard_recovery_sms_hour' AND NOT tgisinternal;""")
    return float(saved) if saved else None


def read_receipt(api, tenant, session, receipt):
    path = tenant.path + "/data/receipts"
    token = session["access_token"]
    require(api.call("GET", path + "/" + receipt["id"], token) == receipt and
            api.call("GET", path, token) == [receipt], "SMS buyer could not read its original private receipt")


def race_next_window(api, tenant, baseline):
    before = api.sms_counts(tenant.id)
    actual = used(api, tenant)
    # In this disposable recovery database only, shift the unchanged accounting
    # into the prior hour. Shift the recovery cutoff and any legacy upgrade hold
    # equally, keeping the installed functions and their normal behavior intact.
    if not baseline:
        previous = cutoff(api, tenant)
        require(previous is not None, "Expected a restore-hour trigger before simulating time")
        new_arg = datetime.fromtimestamp(previous - 3600, timezone.utc).isoformat(timespec="microseconds")
        sql(api, tenant, f"""CREATE OR REPLACE TRIGGER guard_recovery_sms_hour BEFORE INSERT
            ON nexus.auth_phone_usage FOR EACH ROW EXECUTE FUNCTION nexus.guard_recovery_sms_hour('{new_arg}');""")
        require(cutoff(api, tenant) == previous - 3600, "Fixture failed to shift the restore cutoff by one hour")
        legacy_hold = sql(api, tenant, """SELECT convert_from(substring(tgargs FROM 1 FOR octet_length(tgargs)-1),'UTF8')
            FROM pg_trigger WHERE tgrelid='nexus.auth_phone_usage'::regclass
            AND tgname='canonical_sms_hour' AND tgnargs=1 AND NOT tgisinternal;""")
        if legacy_hold:
            earlier_hour = int(legacy_hold) - 3600
            sql(api, tenant, f"""CREATE OR REPLACE TRIGGER canonical_sms_hour BEFORE INSERT OR DELETE
                ON nexus.auth_phone_usage FOR EACH ROW EXECUTE FUNCTION nexus.canonical_sms_hour('{earlier_hour}');""")
    aged = sql(api, tenant, """UPDATE nexus.auth_phone_usage SET hour=hour-interval '1 hour'
                              WHERE hour=date_trunc('hour',now()) RETURNING messages;""")
    require((int(aged) if aged else None) == actual and used(api, tenant) is None,
            "Aging the recovered quota window changed the historical charge count")
    gate = Barrier(3, timeout=15)

    def contender():
        gate.wait()
        return start(api, tenant)

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(contender) for _ in range(3)]
        outcomes = [future.result() for future in futures]
    statuses = sorted(status for status, _ in outcomes)
    challenges = [challenge for status, challenge in outcomes if status == 200]
    require(statuses == [200, 200, 429] and len(set(challenges)) == LIMIT, "Concurrent quota admission diverged")
    require(start(api, tenant)[0] == 429, "The completed race permitted an additional send")
    after = api.sms_counts(tenant.id)
    require(after["sends"] - before["sends"] == LIMIT and after["checks"] == before["checks"],
            "Provider calls disagreed with the two admitted concurrent sends")
    session = sign_in(api, tenant, challenges[0])
    replay = api.call("POST", tenant.path + "/auth/phone_finish",
                      data={"challenge": challenges[1], "code": api.sms_code}, expected=401)
    require(replay["error"]["code"] == "invalid_credentials" and
            api.sms_counts(tenant.id) == {"sends": after["sends"], "checks": after["checks"] + 1},
            "A second handle for the same number outlived successful verification")
    return session, {"race_http": statuses, "extra_http": 429, "gateway_sends": after["sends"] - before["sends"],
                     "gateway_verifications": 1, "aged_bucket_messages": actual}


def exercise(source, projects, admin, backup, restore, baseline, hour):
    shop, neighbor = projects.values()
    first = send_and_sign_in(source, shop)
    receipt = source.call("POST", shop.path + "/data/receipts", first["access_token"], {"title": "SMS buyer receipt"})
    read_receipt(source, shop, first, receipt)
    source.call("PATCH", neighbor.path, admin, {"status": "archived"})
    at_snapshot = counts(source, projects)
    require(at_snapshot == {"shop": {"sends": 1, "checks": 1}, "neighbor": {"sends": 0, "checks": 0}},
            "Unexpected gateway activity before the backup")
    require(sql(source, neighbor, "SELECT count(*) FROM nexus.auth_phone_usage;") == "0",
            "Expected a genuinely empty neighbor quota history")
    snapshot_time = check_hour(source, shop, hour)
    backup()
    source.call("PATCH", neighbor.path, admin, {"status": "active"})
    second = send_and_sign_in(source, shop)
    require(second["user"] == first["user"], "SMS login changed the original shopper")
    neighbor_session = send_and_sign_in(source, neighbor)
    require(neighbor_session["user"] != first["user"] and send_and_sign_in(source, neighbor)["user"] ==
            neighbor_session["user"], "The same number must identify independent local tenant accounts")
    retained = []
    for tenant in projects.values():
        require(start(source, tenant)[0] == 429, "Source accepted a third SMS within this database hour")
        retained.extend(approved_source_keys(source, tenant.path, tenant.editor, "editor"))
    exhausted = counts(source, projects)
    require(all(v == {"sends": LIMIT, "checks": LIMIT} for v in exhausted.values()), "Source overran the gateway cap")
    exhausted_time = check_hour(source, shop, hour)

    recovered = restore(retained)
    recovered_time = check_hour(recovered, shop, hour)
    states = {p["id"]: p["status"] for p in recovered.call("GET", "/v1/projects", admin)}
    require(states == {shop.id: "active", neighbor.id: "archived"}, "Snapshot project states changed")
    recovered.call("PATCH", neighbor.path, admin, {"status": "active"})
    recovered.call("GET", shop.path + "/data/receipts/" + receipt["id"], first["access_token"], expected=401)
    initial_usage = {label: used(recovered, tenant) for label, tenant in projects.items()}
    require(initial_usage == {"shop": 1, "neighbor": None}, "Restored usage differed from actual snapshot charges")
    cutoffs = {label: cutoff(recovered, tenant) for label, tenant in projects.items()}
    if baseline:
        require(all(value is None for value in cutoffs.values()), "The historical operator already installed a cutoff")
    else:
        require(len(set(cutoffs.values())) == 1 and cutoffs["shop"] is not None and hour <= cutoffs["shop"] < hour + 3600,
                "Both restored projects must share the same current database-hour cutoff")
    statuses = {}
    for label, tenant in projects.items():
        require(recovered.call("GET", tenant.path + "/auth/providers")["phone"], "Recovered SMS provider is disabled")
        require(recovered.sms_counts(tenant.id) == {"sends": 0, "checks": 0}, "Unexpected recovered provider traffic")
        allowed = LIMIT - at_snapshot[label]["sends"] if baseline else 0
        statuses[label] = []
        for _ in range(allowed):
            session = send_and_sign_in(recovered, tenant)
            statuses[label].append(200)
            if tenant is shop:
                require(session["user"] == first["user"], "Fresh SMS did not recover the snapshot account")
                read_receipt(recovered, shop, session, receipt)
        status, _ = start(recovered, tenant)
        statuses[label].append(status)
        require(status == 429 and recovered.sms_counts(tenant.id) == {"sends": allowed, "checks": allowed},
                "Same-hour restore forwarded a disallowed SMS to the provider")
    same_window = counts(recovered, projects)
    # Distinct destination numbers exercise the shared project budget without
    # serializing all attempts on a single phone's advisory lock.
    lanes = 12
    gate = Barrier(lanes)
    tenants = list(projects.values())

    def blocked_request(index):
        gate.wait(timeout=15)
        phone = f"+120255501{index:02d}"
        return start(recovered, tenants[index % len(tenants)], phone)[0]

    with ThreadPoolExecutor(max_workers=lanes) as callers:
        burst = list(callers.map(blocked_request, range(lanes)))
    require(burst == [429] * lanes and counts(recovered, projects) == same_window,
            "Concurrent same-hour requests sent an additional SMS")
    require(all(sql(recovered, tenant, "SELECT count(*) FROM nexus.auth_phone;") == "0" for tenant in tenants),
            "A denied SMS left a pending challenge")
    post_admission_usage = {label: used(recovered, tenant) for label, tenant in projects.items()}
    require(post_admission_usage == ({"shop": LIMIT, "neighbor": LIMIT} if baseline else initial_usage),
            "The restore-hour gate changed usage without admitting a send")
    combined_same_hour = {label: exhausted[label]["sends"] + same_window[label]["sends"] for label in projects}
    require(combined_same_hour == ({"shop": 3, "neighbor": 4} if baseline else {"shop": LIMIT, "neighbor": LIMIT}),
            "Combined provider ledgers disagree with the same-hour billable sends")
    race_time = check_hour(recovered, shop, hour)
    races = {}
    for label, tenant in projects.items():
        session, races[label] = race_next_window(recovered, tenant, baseline)
        if tenant is shop:
            require(session["user"] == first["user"], "Restored SMS ceremony did not preserve the shopper account")
            read_receipt(recovered, shop, session, receipt)
            recovered.call("GET", neighbor.path + "/auth/me", session["access_token"], expected=401)
            source.call("GET", shop.path + "/auth/me", session["access_token"], expected=401)
        else:
            recovered.call("GET", shop.path + "/data/receipts/" + receipt["id"], session["access_token"], expected=401)
        require(start(source, tenant)[0] == 429, "Simulating the recovered hour affected the original budget")
        require(recovered.call("GET", tenant.path + "/schema", tenant.editor) == tenant.schema,
                "The frozen bookstore changed during recovery")
    read_receipt(source, shop, first, receipt)
    read_receipt(source, shop, second, receipt)
    require(source.call("GET", neighbor.path + "/auth/me", neighbor_session["access_token"]) == neighbor_session["user"],
            "Recovery disturbed the source neighbor session")
    require(counts(source, projects) == exhausted, "Recovered requests affected the source gateway")
    recovery_final = counts(recovered, projects)
    combined_final = {label: exhausted[label]["sends"] + recovery_final[label]["sends"] for label in projects}
    require(all(combined_final[label] == combined_same_hour[label] + LIMIT for label in projects),
            "Combined provider ledgers disagree with actual race winners")
    finished = check_hour(recovered, shop, hour)
    check_hour(source, shop, hour)
    return {"result": "passed", "mode": "baseline" if baseline else "acceptance", "hourly_cap": LIMIT,
            "scope": "pg_dumpall logical restore using private HTTPS verification gateways",
            "db_hour_start_utc": utc(hour), "source_pre_backup_utc": snapshot_time,
            "source_budget_exhausted_utc": exhausted_time, "recovered_api_ready_utc": recovered_time,
            "recovered_bucket_simulation_utc": race_time, "recovered_checks_completed_utc": finished,
            "source_gateway_at_snapshot": at_snapshot, "source_gateway_final": exhausted,
            "neighbor_archived_with_empty_quota_history": True, "source_third_sms_http": 429,
            "concurrent_same_hour_denials": len(burst), "concurrent_gateway_sends": 0,
            "recovered_same_hour_http": statuses, "recovered_gateway_same_hour": same_window,
            "restore_cutoff_utc": {label: utc(value) if value is not None else None for label, value in cutoffs.items()},
            "physical_usage_at_restore": initial_usage, "physical_usage_after_same_hour_requests": post_admission_usage,
            "provider_topology": "Independent private HTTPS recorders share each project's fixture service credentials.",
            "combined_gateway_sends_same_hour": combined_same_hour, "combined_gateway_sends_final": combined_final,
            "next_window_method": "Moved each restored current usage row, recovery cutoff and legacy upgrade hold, when present, back one hour. The database clock and source stayed unchanged.",
            "recovered_next_window": races, "recovered_gateway_final": recovery_final,
            "source_budget_and_sessions_preserved": True, "recovered_original_buyer_and_receipt": True,
            "foreign_project_session_http": 401, "foreign_cluster_session_http": 401}


def scenario(source, admin, backup, restore, *, baseline):
    projects = {label: Bookstore.create(source, admin, "SMS-books-" + label) for label in ("shop", "neighbor")}
    source.enable_sms({tenant.id: LIMIT for tenant in projects.values()})
    for tenant in projects.values():
        require(source.call("GET", tenant.path + "/auth/providers")["phone"], "Source SMS provider is disabled")
    shop = projects["shop"]
    # Use the database's actual quota clock. Wait out a short remaining window before taking any measurements.
    hour, now = clock(source, shop)
    while hour + 3600 - now < 120:
        time.sleep(min(30, hour + 3600 - now + 0.2))
        hour, now = clock(source, shop)
    try:
        return exercise(source, projects, admin, backup, restore, baseline, hour)
    except AssertionError:
        check_hour(source, shop, hour)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--source-core", type=executable)
    parser.add_argument("--ops-dir", type=Path, default=ROOT / "ops")
    parser.add_argument("--go", default="go")
    parser.add_argument("--baseline", action="store_true", help="Expect only saved charges on the previous restore")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    for attempt in range(2):
        try:
            result = run_private_restore(args.core, args.ops_dir.resolve(), args.go,
                                         partial(scenario, baseline=args.baseline), args.source_core, sms_gateway=True)
            break
        except HourChanged:
            if attempt:
                raise
    report = json.dumps(result, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
