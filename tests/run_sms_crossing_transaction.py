#!/usr/bin/env python3
"""Hold a live legacy phone_start transaction across a real UTC quota boundary.

Run at HH:58 UTC on a warm host. Exit 77 if the disposable peers complete
setup outside the 15–180 second window before the next UTC hour.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
import json
from pathlib import Path
import signal
import time

from recovery import ROOT
from recovery_trust import require
from run_queue_recovery import executable, interrupt
from run_restored_passwords import Bookstore
from run_restored_sessions import run_private_restore
from run_restored_sms import clock, read_receipt, send_and_sign_in, sign_in, sql, start, utc
from run_restored_sms_rollover import OutsideWindow
from run_sms_peer_timezones import OTHER_NUMBER, ledger


def install_observer(api, tenant):
    role = "nr_" + tenant.id
    sql(api, tenant, f"""
        CREATE SCHEMA sms_observer;
        CREATE TABLE sms_observer.challenges
            (pid int, xact timestamptz, inserted timestamptz, peer text, zone text);
        CREATE TABLE sms_observer.lock_crossing
            (pid int, xact timestamptz, waiting_since timestamptz, observed timestamptz,
             releasing timestamptz, released timestamptz);
        GRANT USAGE ON SCHEMA sms_observer TO {role};
        GRANT INSERT ON sms_observer.challenges TO {role};
        CREATE FUNCTION sms_observer.observe_challenge() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO sms_observer.challenges VALUES
                (pg_backend_pid(),transaction_timestamp(),clock_timestamp(),
                 current_setting('application_name'),current_setting('TimeZone'));
            RETURN NULL;
        END; $$;
        CREATE TRIGGER sms_crossing_observer AFTER INSERT ON nexus.auth_phone
            FOR EACH ROW EXECUTE FUNCTION sms_observer.observe_challenge();
    """)


def hold_until_boundary(api, tenant, boundary):
    # The holder uses a private PostgreSQL session in the disposable database.
    # Its session lock has the same binary key as the real phone_start. The
    # connection closes on all error paths and releases any remaining lock.
    sql(api, tenant, f"""
        SET application_name='sms_crossing_holder';
        SET statement_timeout='185s';
        SET lock_timeout='2s';
        DO $probe$
        DECLARE target timestamptz := to_timestamp({boundary});
            lock_key bigint := hashtextextended('{OTHER_NUMBER}',72);
            waiter int; began timestamptz; waiting timestamptz; observed timestamptz;
            releasing timestamptz; released timestamptz;
        BEGIN
            PERFORM pg_advisory_lock(lock_key);
            PERFORM pg_sleep_until(target-interval '4 seconds');
            LOOP
                PERFORM pg_stat_clear_snapshot();
                SELECT a.pid,a.xact_start,l.waitstart,clock_timestamp() INTO waiter,began,waiting,observed
                FROM pg_stat_activity a JOIN pg_locks l ON l.pid=a.pid
                WHERE a.datname=current_database() AND a.usename='nr_{tenant.id}'
                    AND a.application_name='sms_source' AND a.wait_event_type='Lock'
                    AND a.wait_event='advisory' AND l.locktype='advisory' AND NOT l.granted
                    AND l.waitstart IS NOT NULL AND pg_backend_pid()=ANY(pg_blocking_pids(a.pid));
                IF FOUND THEN EXIT; END IF;
                IF clock_timestamp() >= target THEN
                    RAISE EXCEPTION 'Did not observe the legacy transaction waiting before UTC rollover';
                END IF;
                PERFORM pg_sleep(0.02);
            END LOOP;
            IF NOT (began <= waiting AND waiting <= observed AND observed < target) THEN
                RAISE EXCEPTION 'Legacy transaction failed the pre-boundary timing condition';
            END IF;
            PERFORM pg_sleep_until(target+interval '200 milliseconds');
            releasing := clock_timestamp();
            IF NOT pg_advisory_unlock(lock_key) THEN RAISE EXCEPTION 'Expected the fixture lock'; END IF;
            released := clock_timestamp();
            INSERT INTO sms_observer.lock_crossing VALUES (waiter,began,waiting,observed,releasing,released);
        END; $probe$;
    """)


def sleep_until(api, tenant, epoch):
    sql(api, tenant, f"SELECT pg_sleep_until(to_timestamp({epoch}));")


def scenario(previous, admin, start_peer, *, same_hour):
    shop = Bookstore.create(previous, admin, "SMS-in-flight-UTC-order")
    limit = 2 if same_hour else 1
    previous.enable_sms({shop.id: limit})
    candidate = start_peer()
    require(previous.database_container == candidate.database_container, "Peers must share one PostgreSQL cluster")
    hour, now = clock(previous, shop)
    boundary = hour + 3600
    if same_hour and boundary - now < 25:
        raise OutsideWindow("Same-hour preflight requires at least 25 seconds remaining in the UTC hour.")
    if not same_hour and not 15 <= boundary - now <= 180:
        raise OutsideWindow(f"Expected 15–180s until the real UTC hour after startup; observed {boundary-now:.1f}s.")
    canonical = sql(previous, shop, """SELECT count(*) FROM pg_trigger WHERE tgrelid='nexus.auth_phone_usage'::regclass
                                       AND tgname='canonical_sms_hour' AND NOT tgisinternal AND tgenabled='O';""")
    require(canonical == "1" and ledger(previous, shop) == {}, "Expected an idle, migrated ordinary project")
    install_observer(previous, shop)
    original = send_and_sign_in(previous, shop)
    receipt = previous.call("POST", shop.path + "/data/receipts", original["access_token"],
                            {"title": "Last-hour purchase"})
    before = previous.sms_counts(shop.id)
    require(before == {"sends": 1, "checks": 1} and ledger(previous, shop) == {utc(hour): 1},
            "Previous UTC hour did not consume its one allowed send")
    read_receipt(candidate, shop, original, receipt)
    if same_hour:
        _, now = clock(previous, shop)
        target = int(now) + 10
        if target + 5 >= boundary:
            raise OutsideWindow("The same-hour preflight would overlap a UTC boundary.")
    else:
        target = boundary

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(hold_until_boundary, previous, shop, target)
        for _ in range(35):
            if holder.done():
                holder.result()
                raise AssertionError("The fixture released its lock before the crossing request")
            held = sql(previous, shop, """
                SELECT EXISTS(SELECT FROM pg_stat_activity a JOIN pg_locks l ON l.pid=a.pid
                   WHERE a.datname=current_database() AND a.application_name='sms_crossing_holder'
                     AND l.locktype='advisory' AND l.granted);
            """)
            if held == "t":
                break
            time.sleep(0.05)
        else:
            raise AssertionError("Could not observe the fixture holding the advisory lock")
        sleep_until(previous, shop, target - 5)
        # Refresh the older peer's idle pool just before the critical interval.
        require(previous.call("GET", shop.path + "/auth/me", original["access_token"]) == original["user"],
                "Could not warm the older peer using the original session")
        sleep_until(previous, shop, target - 2.25)
        try:
            status, challenge = start(previous, shop, OTHER_NUMBER)
        finally:
            holder.result(timeout=6)

    require(status == 200, "Older in-flight transaction did not obtain its expected reservation")
    fields = sql(previous, shop, """
        SELECT extract(epoch FROM h.xact),extract(epoch FROM h.waiting_since),extract(epoch FROM h.observed),
               extract(epoch FROM h.releasing),extract(epoch FROM h.released),extract(epoch FROM c.inserted)
        FROM sms_observer.lock_crossing h JOIN sms_observer.challenges c ON (h.pid,h.xact)=(c.pid,c.xact)
        WHERE c.peer='sms_source' AND c.zone='UTC';
    """).split("|")
    require(len(fields) == 6, "Could not trace the waiting legacy transaction to its committed SMS challenge")
    began, waiting, observed, releasing, released, inserted = map(float, fields)
    # The target can run immediately after unlock on another CPU. Its insert may
    # precede the holder's observation immediately AFTER pg_advisory_unlock().
    require(began <= waiting <= observed < target <= releasing <= released and releasing <= inserted
            and released - waiting < 5, "Measured wait and admission did not straddle the requested release time")
    if same_hour:
        require(hour <= began <= inserted < boundary, "Preflight unexpectedly crossed a UTC hour")
    charged = ledger(previous, shop)
    after = previous.sms_counts(shop.id)
    charged_hour = hour if same_hour else boundary
    require(charged.get(utc(charged_hour)) == limit and after == {"sends": 2, "checks": 1},
            "Charged UTC usage and private provider ledger disagree")
    require(start(candidate, shop)[0] == 429 and candidate.sms_counts(shop.id) == after,
            "Upgraded peer did not enforce the already spent UTC hour")
    second = sign_in(candidate, shop, challenge)
    require(second["user"] != original["user"] and
            candidate.call("GET", shop.path + "/data/receipts", second["access_token"]) == [],
            "Second shopper inherited the old buyer's private purchase")
    read_receipt(previous, shop, original, receipt)
    read_receipt(candidate, shop, original, receipt)
    final = previous.sms_counts(shop.id)
    require(final == {"sends": 2, "checks": 2}, "Provider activity diverged from redeemed challenges")
    return {"result": "passed", "mode": "same_hour_control" if same_hour else "actual_utc_hour_rollover",
            "hourly_cap": limit, "initial_hour_start_utc": utc(hour), "observed_utc_hour_change": not same_hour,
            "probe_instant_utc": utc(target), "legacy_transaction_started_utc": utc(began),
            "advisory_wait_started_utc": utc(waiting), "verified_waiting_utc": utc(observed),
            "unlock_started_utc": utc(releasing), "unlock_completed_utc": utc(released),
            "same_transaction_challenge_inserted_utc": utc(inserted),
            "wait_until_unlock_milliseconds": round((released-waiting)*1000, 3),
            "old_peer_phone_start_http": status, "new_peer_repeat_http": 429,
            "ledger_after_admission": charged, "gateway_before_wait": before,
            "gateway_after_admission_and_denial": after, "gateway_after_redemption": final,
            "original_session_and_private_receipt_preserved": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--previous-core", type=executable, required=True)
    parser.add_argument("--same-hour-control", action="store_true",
                        help="Exercise the real waiter and lock release inside one UTC hour with a cap of two")
    parser.add_argument("--go", default="go")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    try:
        report = run_private_restore(args.core, ROOT / "ops", args.go, partial(scenario, same_hour=args.same_hour_control),
                                     args.previous_core,
                                     sms_gateway=True, live_upgrade=True,
                                     peer_timezones={"source": "UTC", "recovered": "UTC"})
    except OutsideWindow as exc:
        report = {"result": "skipped", "reason": str(exc), "observed_utc": datetime.now(timezone.utc).isoformat()}
    data = json.dumps(report, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(data, encoding="utf-8")
    print(data, end="")
    if report["result"] == "skipped":
        raise SystemExit(77)
