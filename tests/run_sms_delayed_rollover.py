#!/usr/bin/env python3
"""Restore a pre-UTC-bookkeeping bookstore while the real UTC quota hour changes.

Launch at HH:58:00–HH:58:25 UTC with a warm test host. The disposable source
must finish bootstrap 60–120 seconds before the next UTC hour. Outside that
database-clock window the runner exits 77.
"""

import argparse
from datetime import datetime, timezone
from functools import partial
import json
from pathlib import Path
import signal
import time

from recovery import ROOT, approved_source_keys, cmd
from recovery_trust import require
from run_queue_recovery import executable, interrupt
from run_restored_passwords import Bookstore
from run_restored_sessions import run_private_restore
from run_restored_sms import LIMIT, clock, counts, cutoff, read_receipt, send_and_sign_in, sql, start, utc
from run_restored_sms_rollover import OutsideWindow, state_in_hour


ZONE, OFFSET = "Asia/Kathmandu", 20700


def ledger(api, tenant):
    return json.loads(sql(api, tenant, """
        SELECT coalesce(json_agg(json_build_array(extract(epoch FROM hour)::bigint, messages)
                                 ORDER BY hour), '[]') FROM nexus.auth_phone_usage;
    """))


def argument_count(api, tenant):
    raw = sql(api, tenant, """SELECT tgnargs FROM pg_trigger WHERE tgrelid='nexus.auth_phone_usage'::regclass
                        AND tgname='canonical_sms_hour' AND NOT tgisinternal;""")
    return int(raw) if raw else None


def place_probe(api, shop, boundary):
    # The snapshot holds a trusted fixture hook. Only the generated operator
    # login triggers the delay; no source API call can run this function.
    sql(api, shop, f"""
        BEGIN;
        CREATE SCHEMA sms_restore_probe;
        CREATE TABLE sms_restore_probe.observation(
            entered timestamptz NOT NULL, released timestamptz NOT NULL, before_first_install boolean NOT NULL
        );
        CREATE FUNCTION sms_restore_probe.delay_sanitizer() RETURNS trigger
            LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog
            AS $probe$
            DECLARE entered timestamptz := clock_timestamp();
                    target timestamptz := to_timestamp({boundary}) + interval '250 milliseconds';
            BEGIN
                IF current_user !~ '^recovery_[0-9a-f]{{24}}$' THEN
                    RETURN NULL;
                END IF;
                IF target <= entered OR target-entered > interval '120 seconds' THEN
                    RAISE EXCEPTION 'Disposable SMS fixture missed its real UTC window';
                END IF;
                PERFORM pg_sleep_until(target);
                INSERT INTO sms_restore_probe.observation
                    VALUES (entered, clock_timestamp(), NOT EXISTS (
                        SELECT FROM pg_trigger WHERE tgrelid='nexus.auth_phone_usage'::regclass
                        AND tgname='canonical_sms_hour'
                    ));
                RETURN NULL;
            END;
            $probe$;
        REVOKE ALL ON FUNCTION sms_restore_probe.delay_sanitizer() FROM PUBLIC;
        CREATE TRIGGER delay_sms_fixture BEFORE TRUNCATE ON nexus.auth_passkeys
            FOR EACH STATEMENT EXECUTE FUNCTION sms_restore_probe.delay_sanitizer();
        COMMIT;
    """)


def scenario(source, admin, backup, restore, *, expect_install_hour_hold):
    # The restore sanitizes registered projects in ID order. Delaying the
    # first tenant guarantees both empty and used ledgers cross the boundary.
    shop, neighbor = sorted((Bookstore.create(source, admin, "SMS-delayed-" + name)
                             for name in ("books", "titles")), key=lambda tenant: tenant.id)
    projects = {"shop": shop, "neighbor": neighbor}
    _, now = clock(source, shop)
    boundary = (int(now) // 3600 + 1) * 3600
    if not 60 <= boundary - now <= 120:
        raise OutsideWindow(f"Delayed restore requires source setup 60–120s before the UTC hour; "
                            f"observed {boundary - now:.1f}s.")
    legacy_hour = boundary - 45 * 60
    for tenant in projects.values():
        require(argument_count(source, tenant) is None, "The source already uses UTC SMS normalization")
        sql(source, tenant, f"ALTER ROLE nr_{tenant.id} IN DATABASE nx_{tenant.id} SET TimeZone TO '{ZONE}';")
        state_in_hour(source, tenant, ZONE, OFFSET, legacy_hour, False)

    place_probe(source, shop, boundary)
    source.enable_sms({tenant.id: LIMIT for tenant in projects.values()})
    buyer = send_and_sign_in(source, shop)
    receipt = source.call("POST", shop.path + "/data/receipts", buyer["access_token"],
                          {"title": "Purchased before delayed restore"})
    read_receipt(source, shop, buyer, receipt)
    snapshot_usage = {label: ledger(source, tenant) for label, tenant in projects.items()}
    require(snapshot_usage == {"shop": [[legacy_hour, 1]], "neighbor": []},
            "Expected one actual fractional-hour charge and an untouched neighbor")
    approved = [row for tenant in projects.values()
                for row in approved_source_keys(source, tenant.path, tenant.editor, "editor")]
    source.call("PATCH", neighbor.path, admin, {"status": "archived"})
    backup()
    source.call("PATCH", neighbor.path, admin, {"status": "active"})
    require(send_and_sign_in(source, shop)["user"] == buyer["user"], "Source phone identity changed")
    for _ in range(LIMIT):
        send_and_sign_in(source, neighbor)
    for tenant in projects.values():
        require(start(source, tenant)[0] == 429, "The legacy source exceeded its own limit")
    source_counts = counts(source, projects)
    require(all(value == {"sends": LIMIT, "checks": LIMIT} for value in source_counts.values()),
            "The local source recorder disagreed with the legacy ledger")
    cmd(["docker", "stop", "--time", "2", source.container])
    require(cmd(["docker", "inspect", "--format", "{{.State.Running}}", source.container]).stdout.strip() == b"false",
            "The legacy source was still running before restore")
    _, fenced = clock(source, shop)

    recovered = restore(approved)
    stamps = sql(recovered, shop, """
        SELECT extract(epoch FROM entered), extract(epoch FROM released), before_first_install
        FROM sms_restore_probe.observation;
    """).split("|")
    require(len(stamps) == 3 and stamps[2] == "t", "Expected one restore delay before the canonical trigger existed")
    entered, released = map(float, stamps[:2])
    cutoffs = {label: cutoff(recovered, tenant) for label, tenant in projects.items()}
    require(None not in cutoffs.values() and len(set(cutoffs.values())) == 1 and
            fenced <= cutoffs["shop"] <= entered < boundary <= released < boundary + 120,
            "The real UTC boundary did not fall between the common recovery cutoff and first install")
    require({p["id"]: p["status"] for p in recovered.call("GET", "/v1/projects", admin)} ==
            {shop.id: "active", neighbor.id: "archived"}, "Frozen project registry changed on recovery")
    recovered.call("PATCH", neighbor.path, admin, {"status": "active"})
    initial = {label: ledger(recovered, tenant) for label, tenant in projects.items()}
    require(initial == snapshot_usage, "The delayed installation changed a historical charge")
    arguments = {label: argument_count(recovered, tenant) for label, tenant in projects.items()}
    expected_arguments = {"shop": 1 if expect_install_hour_hold else 0, "neighbor": 0}
    require(arguments == expected_arguments, "The restored ledgers did not have their expected UTC guard arguments")
    if expect_install_hour_hold:
        hold_epoch = sql(recovered, shop, """
            SELECT convert_from(substring(tgargs FROM 1 FOR octet_length(tgargs)-1),'UTF8')
            FROM pg_trigger WHERE tgrelid='nexus.auth_phone_usage'::regclass AND tgname='canonical_sms_hour';
        """)
        require(int(hold_epoch) == boundary, "Expected the legacy cutoff to hold the entire new UTC hour")
    prior_counts = counts(recovered, projects)
    require(all(value == {"sends": 0, "checks": 0} for value in prior_counts.values()),
            "Recovery contacted the provider before any HTTP request")
    admission = {}
    for label, tenant in projects.items():
        tick, used = state_in_hour(recovered, tenant, ZONE, OFFSET, boundary, True)
        require(tick >= released and used is None, "A fresh UTC hour already had a charge")
        admission[label] = []
        if expect_install_hour_hold and tenant is shop:
            for _ in range(LIMIT + 1):
                status, _ = start(recovered, tenant)
                admission[label].append(status)
                require(status == 429, "Expected the previous restore to withhold the new UTC hour")
            require(ledger(recovered, shop) == snapshot_usage[label], "A held request changed the saved count")
            continue
        for _ in range(LIMIT):
            signed = send_and_sign_in(recovered, tenant)
            admission[label].append(200)
            if tenant is shop:
                require(signed["user"] == buyer["user"], "Restored login changed the buyer identity")
                read_receipt(recovered, shop, signed, receipt)
            else:
                require(signed["user"]["id"] != buyer["user"]["id"], "Neighbor inherited the buyer identity")
        status, _ = start(recovered, tenant)
        admission[label].append(status)
        require(status == 429 and
                state_in_hour(recovered, tenant, ZONE, OFFSET, boundary, True)[1] == LIMIT,
                "The first new UTC hour did not enforce the ordinary project limit")
    recovered_counts = counts(recovered, projects)
    expected_counts = {**source_counts, "shop": {"sends": 0, "checks": 0}} if expect_install_hour_hold else source_counts
    require(recovered_counts == expected_counts and counts(source, projects) == source_counts,
            "Actual provider admissions diverged from the expected cap")
    return {"result": "passed", "mode": "legacy_restore_spans_real_utc_hour", "hourly_cap": LIMIT,
            "legacy_role_timezone": ZONE, "legacy_bucket_utc": utc(legacy_hour),
            "scope": "frozen bookstores, source and recovery on separate private TLS provider networks",
            "source_fenced_utc": utc(fenced), "common_restore_cutoff_utc": utc(cutoffs["shop"]),
            "probe_entered_utc": utc(entered), "utc_hour_boundary": utc(boundary),
            "probe_released_before_first_install_utc": utc(released),
            "probe_delay_seconds": round(released-entered, 3), "original_fractional_count_after_restore": 1,
            "neighbor_usage_rows_after_restore": 0, "canonical_trigger_arg_counts": arguments,
            "source_provider": source_counts, "recovered_provider_before_requests": prior_counts,
            "recovered_provider_after_requests": recovered_counts,
            "admission_after_boundary": admission, "extra_install_hour_hold_observed": expect_install_hour_hold,
            "original_phone_buyer_read_private_receipt_after_restore": not expect_install_hour_hold}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True, help="Candidate recovery binary.")
    parser.add_argument("--source-core", type=executable, required=True, help="Previous binary using local-hour SMS buckets.")
    parser.add_argument("--ops-dir", type=Path, default=ROOT / "ops")
    parser.add_argument("--expect-install-hour-hold", action="store_true",
                        help="Replay the intermediate UTC operator version that blocks the used store for an extra hour.")
    parser.add_argument("--go", default="go")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    started = time.monotonic()

    def timeout(_signum, _frame):
        raise TimeoutError("Delayed UTC-hour restore exceeded its 240-second bound")

    signal.signal(signal.SIGALRM, timeout)
    signal.setitimer(signal.ITIMER_REAL, 240)
    try:
        result = run_private_restore(args.core, args.ops_dir.resolve(), args.go,
                                     partial(scenario, expect_install_hour_hold=args.expect_install_hour_hold),
                                     args.source_core, sms_gateway=True)
    except OutsideWindow as exc:
        result = {"result": "skipped", "reason": str(exc), "observed_utc": datetime.now(timezone.utc).isoformat()}
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    result["elapsed_seconds_including_cleanup"] = round(time.monotonic() - started, 3)
    report = json.dumps(result, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
    if result["result"] == "skipped":
        raise SystemExit(77)
