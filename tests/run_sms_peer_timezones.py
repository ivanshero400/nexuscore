#!/usr/bin/env python3
"""Check one project SMS slot across two live HTTP peers with different database session time zones."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import partial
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
from run_restored_sms import HourChanged, NUMBER, counts, read_receipt, sign_in, sql, start, utc


ZONES = {"source": "UTC", "recovered": "Asia/Kathmandu"}
# The legacy peer's civil-hour boundary is one minute after the UTC boundary.
LEGACY_AHEAD = {"source": "NXT0:01", "recovered": "UTC"}
OTHER_NUMBER = "+12025550124"


def observe_sessions(api, project):
    # Observe successful client sessions at the point of challenge insertion. The
    # observer reads settings only, records no challenge or phone, and never touches quota.
    role = "nr_" + project.id
    sql(api, project, f"""
        CREATE SCHEMA sms_observer;
        CREATE TABLE sms_observer.admissions (peer text, zone text, login name);
        GRANT USAGE ON SCHEMA sms_observer TO {role};
        GRANT INSERT ON sms_observer.admissions TO {role};
        CREATE FUNCTION sms_observer.observe() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO sms_observer.admissions VALUES
                (current_setting('application_name'),current_setting('TimeZone'),session_user);
            RETURN NULL;
        END; $$;
        CREATE TRIGGER observe_admission AFTER INSERT ON nexus.auth_phone
            FOR EACH ROW EXECUTE FUNCTION sms_observer.observe();
    """)


def read_observations(api, project):
    result = sql(api, project, """SELECT peer, zone, login, count(*) FROM sms_observer.admissions
                                  GROUP BY peer, zone, login ORDER BY peer, zone, login;""")
    observed = {}
    for line in result.splitlines():
        peer, zone, user, count = line.split("|")
        require(user == "nr_" + project.id and peer not in observed, "Unexpected challenge database session")
        observed[peer] = {"zone": zone, "admissions": int(count)}
    return observed


def ledger(api, project):
    rows = sql(api, project, """SELECT extract(epoch FROM hour)::bigint, messages
                                FROM nexus.auth_phone_usage ORDER BY hour;""")
    return {utc(int(bucket)): int(amount) for bucket, amount in (row.split("|") for row in rows.splitlines())}


def windows(api, project, zones):
    source, peer, now = sql(api, project, f"""
        SELECT extract(epoch FROM date_trunc('hour',now(),'{zones["source"]}'))::bigint,
               extract(epoch FROM date_trunc('hour',now(),'{zones["recovered"]}'))::bigint,
               extract(epoch FROM now());""").split("|")
    return {"source": int(source), "recovered": int(peer)}, float(now)


def race_first_slot(apis, tenant, canonical_hour, zones):
    require(ledger(apis["source"], tenant) == {}, "Race project already has a quota charge")
    before = apis["source"].sms_counts(tenant.id)
    require(before == {"sends": 0, "checks": 0}, "Recorder already has race project activity")
    gate = Barrier(2, timeout=12)

    def contend(api, phone):
        gate.wait()
        return start(api, tenant, phone)

    with ThreadPoolExecutor(max_workers=2) as clients:
        pending = {key: clients.submit(contend, api, phone) for (key, api), phone in
                   zip(apis.items(), (NUMBER, OTHER_NUMBER))}
        outcomes = {key: f.result(timeout=20) for key, f in pending.items()}
    statuses = {key: outcome[0] for key, outcome in outcomes.items()}
    require(sorted(statuses.values()) == [200, 429], "Two time zones did not agree on the first quota slot")
    winner = next(key for key, status in statuses.items() if status == 200)
    other = next(key for key in apis if key != winner)
    peer = apis[other]

    def challenges():
        return int(sql(peer, tenant, "SELECT count(*) FROM nexus.auth_phone;"))

    after_race = peer.sms_counts(tenant.id)
    saved = ledger(peer, tenant)
    challenge_count = challenges()
    require(after_race == {"sends": 1, "checks": 0} and saved == {utc(canonical_hour): 1} and challenge_count == 1,
            "Race did not produce exactly one provider send, pending challenge and UTC charge")
    sessions = read_observations(peer, tenant)
    require(sessions == {"sms_" + winner: {"zone": zones[winner], "admissions": 1}},
            "Race winner used an unexpected runtime session")
    lanes = 8
    both = list(apis.values())
    burst_gate = Barrier(lanes, timeout=12)

    def retry(i):
        burst_gate.wait()
        return start(both[i % 2], tenant, (NUMBER, OTHER_NUMBER)[i % 2])[0]

    with ThreadPoolExecutor(max_workers=lanes) as clients:
        burst = list(clients.map(retry, range(lanes)))
    after_burst = peer.sms_counts(tenant.id)
    require(burst == [429] * lanes and after_burst == after_race and challenges() == challenge_count
            and ledger(peer, tenant) == saved, "Exhausted project admitted an additional request")
    session = sign_in(peer, tenant, outcomes[winner][1])
    require(apis[winner].call("GET", tenant.path + "/auth/me", session["access_token"]) == session["user"],
            "Race-winning SMS could not be redeemed on the opposite peer")
    require(challenges() == 0 and peer.sms_counts(tenant.id) == {"sends": 1, "checks": 1},
            "Unexpected challenge or provider state after redemption")
    return {"race_http": statuses, "pending_after_race": challenge_count, "usage_after_race": saved,
            "gateway_after_race": after_race, "exhausted_burst_http": burst, "gateway_after_burst": after_burst,
            "redeemed_on": other, "observed_accepted_runtime_sessions": sessions}


def exercise(source, peer, projects, hour, *, baseline, zones):
    shop, neighbor = projects["shop"], projects["neighbor"]
    canonical_hour = hour[next(key for key in zones if zones[key] == "UTC")]
    observation = {"http": {}, "usage_after_first": {}, "usage_after_second": {}}
    signed = {}
    # The first send originates from opposite peers for the two projects.
    # Thus both session configurations are observable even when the next send is denied.
    pairs = {"shop": (source, peer, "source", "recovered"), "neighbor": (peer, source, "recovered", "source")}
    for label in pairs:
        tenant = projects[label]
        first, other, first_label, other_label = pairs[label]
        require(ledger(first, tenant) == {}, "New project has unexpected charges")
        status, pending = start(first, tenant, NUMBER)
        require(status == 200, "First SMS in independent project was refused")
        session = sign_in(other, tenant, pending)
        receipt = other.call("POST", tenant.path + "/data/receipts", session["access_token"],
                             {"title": "Private SMS order"})
        signed[label] = session, receipt
        read_receipt(first, tenant, session, receipt)
        after_first = ledger(first, tenant)
        first_bucket = hour[first_label] if baseline else canonical_hour
        require(after_first == {utc(first_bucket): 1}, "The first reservation used an unexpected quota window")
        observation["usage_after_first"][label] = after_first
        status, second = start(other, tenant, OTHER_NUMBER)
        require(status == (200 if baseline else 429), f"{label} returned unexpected HTTP {status} on its second SMS")
        if baseline:
            other_session = sign_in(first, tenant, second)
            require(other_session["user"] != session["user"] and
                    other.call("GET", tenant.path + "/data/receipts", other_session["access_token"]) == [],
                    "Distinct phone could see the first buyer's receipt")
        after_second = ledger(other, tenant)
        expected = {utc(hour[other_label]): 1} if baseline else {utc(canonical_hour): 1}
        if baseline and hour[first_label] > hour[other_label]:
            expected[utc(hour[first_label])] = 1
        require(after_second == expected, "Second SMS did not produce the expected stored bucket keys")
        observation["usage_after_second"][label] = after_second
        observation["http"][label] = {first_label: 200, other_label: status}
    if not baseline:
        observation["first_slot_contention"] = race_first_slot({"source": source, "recovered": peer},
                                                               projects["race"], canonical_hour, zones)
    recorded = counts(source, projects)
    verify_count = 2 if baseline else 1
    require(recorded == counts(peer, projects) and all(row == {"sends": verify_count, "checks": verify_count}
            for row in recorded.values()), "Local TLS recorder differs from the accepted sends or redemptions")
    settings = {}
    for label in pairs:
        tenant = projects[label]
        settings[label] = read_observations(peer, tenant)
        expected = {"sms_" + key: {"zone": zones[key], "admissions": 1}
                    for key, status in observation["http"][label].items() if status == 200}
        require(settings[label] == expected, "Actual database sessions do not match tested peers")
        other = neighbor if tenant is shop else shop
        session, receipt = signed[label]
        read_receipt(peer, tenant, session, receipt)
        source.call("GET", other.path + "/auth/me", session["access_token"], expected=401)
        require(source.call("GET", tenant.path + "/schema", tenant.editor) == tenant.schema,
                "Frozen project definition changed")
    require(signed["shop"][0]["user"]["id"] != signed["neighbor"][0]["user"]["id"],
            "The same phone unexpectedly shared a buyer across two projects")
    return {"result": "passed", "mode": "baseline" if baseline else "acceptance", "hourly_cap_per_project": 1,
            "peer_database_session_timezones": zones, "observed_accepted_runtime_sessions": settings,
            "local_hour_start_utc_by_peer": {k: utc(v) for k, v in hour.items()},
            "rollout": "Both peers started before SMS traffic", "distinct_numbers_per_project": 2,
            **observation, "gateway_final": recorded, "cross_peer_redemption_each_direction": True,
            "original_private_receipts_preserved": True, "foreign_project_session_http": 401,
            "topology": f"{len(projects)} frozen projects, two HTTP servers, one PostgreSQL cluster, one private TLS recorder."}


def scenario(source, admin, start_peer, *, baseline, zones):
    project_names = ("shop", "neighbor") if baseline else ("shop", "neighbor", "race")
    projects = {key: Bookstore.create(source, admin, "tz-SMS-" + key) for key in project_names}
    for tenant in projects.values():
        observe_sessions(source, tenant)
    source.enable_sms({tenant.id: 1 for tenant in projects.values()})
    peer = start_peer()
    require(source.database_container == peer.database_container, "The test peers must share PostgreSQL")
    shop = projects["shop"]
    while True:
        start_hour, now = windows(source, shop, zones)
        remaining = min(start_hour.values()) + 3600 - now
        ahead = zones != LEGACY_AHEAD or start_hour["source"] > start_hour["recovered"]
        if remaining >= 45 and ahead:
            break
        time.sleep(min(15, max(0.1, remaining + 0.1)))
    require(len(set(start_hour.values())) == 2, "Expected genuinely distinct local hour boundaries")
    if zones == LEGACY_AHEAD:
        require(start_hour["source"] > start_hour["recovered"], "Expected the first peer's hour to start after UTC")
    try:
        result = exercise(source, peer, projects, start_hour, baseline=baseline, zones=zones)
    finally:
        final_hour, now = windows(source, shop, zones)
        if final_hour != start_hour:
            raise HourChanged("A measured database window changed during this run")
    return {**result, "completed_utc": utc(now)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--source-core", type=executable, help="Optional different executable for the first peer")
    parser.add_argument("--baseline", action="store_true", help="Expect historical per-session quota windows")
    parser.add_argument("--legacy-ahead", action="store_true",
                        help="Put the first peer one minute west of UTC and the second in UTC to test legacy cleanup")
    parser.add_argument("--go", default="go")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    zones = LEGACY_AHEAD if args.legacy_ahead else ZONES
    for attempt in range(2):
        try:
            run = partial(scenario, baseline=args.baseline, zones=zones)
            report = run_private_restore(args.core, ROOT / "ops", args.go, run, args.source_core,
                                         sms_gateway=True, peer_timezones=zones)
            break
        except HourChanged:
            if attempt:
                raise
    encoded = json.dumps(report, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")
