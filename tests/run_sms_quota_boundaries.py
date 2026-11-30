#!/usr/bin/env python3
"""Check SMS quota boundaries with the shipped logical restore and PostgreSQL runtime role."""

import argparse
import hashlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from run_queue_recovery import interrupt, local_docker
from run_restore_inventory import CONTROL, LEGACY, ROOT, isolated_restore, require, snapshot


RUNTIME = "nr_" + LEGACY
LIVE = "nexus.auth_phone_usage"
SYNTHETIC = "sms_boundary.auth_phone_usage"
CUTOFF = "2025-11-02T06:00:00Z"  # Second occurrence of 01:00 in New York.
CUTOFF_SQL = """
    SELECT convert_from(substring(tgargs FROM 1 FOR octet_length(tgargs)-1),'UTF8')
    FROM pg_trigger WHERE tgrelid='%s'::regclass AND tgname='guard_recovery_sms_hour'
"""


def copy_trigger(sql, table, name, cutoff=None):
    replacement = ""
    if cutoff:
        replacement = f"installed := replace(installed, quote_literal(({CUTOFF_SQL % LIVE})), quote_literal('{cutoff}'));"
    sql(f"""
        SET search_path TO pg_catalog;
        DO $copy$
        DECLARE installed text;
        BEGIN
            SELECT pg_get_triggerdef(oid) INTO STRICT installed FROM pg_trigger
                WHERE tgrelid='{LIVE}'::regclass AND tgname='{name}';
            installed := replace(installed, ' ON {LIVE} ', ' ON {table} ');
            {replacement}
            EXECUTE installed;
        END;
        $copy$;
    """)


def create_table(sql, table):
    sql(f"""
        CREATE TABLE {table} (LIKE {LIVE} INCLUDING ALL);
        GRANT SELECT,INSERT,UPDATE,DELETE ON {table} TO {RUNTIME};
    """)


def legacy_cases(sql):
    # Reproduce the previous release's SQL and recovery guard before UTC
    # normalization. Historical instants are supplied only to these cases.
    create_table(sql, SYNTHETIC)
    sql(f"""INSERT INTO {SYNTHETIC} VALUES ('2025-11-02 05:00Z',1),('2025-11-02 06:00Z',1),
                                            ('2025-11-02 05:30Z',1),('2025-11-02 06:15Z',1);""")
    copy_trigger(sql, SYNTHETIC, "guard_recovery_sms_hour", CUTOFF)
    require(sql(CUTOFF_SQL % SYNTHETIC) == CUTOFF, "Synthetic cutoff was not installed")
    # Each row gives the local runtime zone, absolute request instant, expected
    # UTC bucket, its initial count (null = no row), and the returned charge.
    inputs = [
        ("UTC", "05:59:59", "05:00", 1, None),
        ("UTC", "06:00:00", "06:00", 1, None),
        ("UTC", "07:00:00", "07:00", None, 1),
        ("Asia/Kathmandu", "06:14:59", "05:15", None, None),
        ("Asia/Kathmandu", "06:15:00", "06:15", 1, 2),
        ("Australia/Darwin", "06:29:59", "05:30", 1, None),
        ("Australia/Darwin", "06:30:00", "06:30", None, 1),
        ("America/New_York", "05:30:00", "05:00", 1, None),
        ("America/New_York", "06:30:00", "06:00", 1, None),
        ("America/New_York", "07:00:00", "07:00", None, 1),
    ]
    rows = []
    for zone, at, bucket, prior, expected in inputs:
        instant = "2025-11-02T" + at + "Z"
        row = charge(sql, SYNTHETIC, zone, f"'{instant}'::timestamptz")
        require((row["bucket"], row["prior"], row["charged"]) ==
                ("2025-11-02T" + bucket + ":00Z", prior, expected),
                f"Unexpected bucket or charge for {zone} at {instant}: {row}")
        rows.append({"zone": zone, "instant": instant, **row})
    return rows


def charge(sql, table, zone, instant="now()", *, persist=False, canonical=False):
    submitted = f"date_trunc('hour', {instant})"
    bucket = f"date_trunc('hour', {instant},'UTC')" if canonical else submitted
    # Same cleanup, conflict target, increment, limit test and returning value
    # as phone_start. Only the deterministic cases replace the transaction clock.
    result = sql(f"""
        BEGIN;
        SET LOCAL ROLE {RUNTIME};
        SET LOCAL TIME ZONE '{zone}';
        SELECT coalesce((SELECT messages FROM {table} WHERE hour={bucket}),-1) AS prior
        \\gset
        DELETE FROM {table} WHERE hour<{submitted};
        WITH charge AS (
            INSERT INTO {table}(hour,messages) VALUES({submitted},1)
            ON CONFLICT(hour) DO UPDATE SET messages={table}.messages+1
                WHERE {table}.messages<2 RETURNING messages
        ) SELECT count(*)=1 AS admitted, coalesce(max(messages),0) AS charged FROM charge
        \\gset
        SELECT json_build_object(
            'bucket',to_char({bucket} AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS"Z"'),
            'legacy_input',to_char({submitted} AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS"Z"'),
            'prior',nullif(:prior,-1), 'charged',nullif(:charged,0),
            'stored',(SELECT messages FROM {table} WHERE hour={bucket}));
        \\if :admitted
        {"COMMIT" if persist else "ROLLBACK"};
        \\else
        ROLLBACK;
        \\endif
    """)
    row = json.loads(result)
    require(row["stored"] == (row["prior"] if row["charged"] is None else row["charged"]),
            f"Unexpected counter mutation: {row}")
    return row


def canonical_cases(sql):
    # On the live restored table the actual recovery cutoff still applies.
    # On the second table only the guard's cutoff argument is changed to an
    # earlier date. All requests use PostgreSQL's unmodified transaction clock.
    table = "sms_boundary.canonical_usage"
    create_table(sql, table)
    copy_trigger(sql, table, "canonical_sms_hour")
    copy_trigger(sql, table, "guard_recovery_sms_hour", CUTOFF)
    cutoff = sql(CUTOFF_SQL % LIVE)
    require(bool(cutoff), "Restored tenant lacks its quota cutoff")
    zones = ("UTC", "Asia/Kathmandu", "Australia/Darwin", "America/New_York")
    live = {zone: charge(sql, LIVE, zone, canonical=True) for zone in zones}
    cutoff_time = datetime.fromisoformat(cutoff)
    for row in live.values():
        allowed = datetime.fromisoformat(row["bucket"]) > cutoff_time
        require(row["prior"] is None and row["charged"] == (1 if allowed else None),
                "The unchanged logical restore guard disagreed with the observed UTC hour")
    # Keep these four real, separate transactions in the same accounting hour.
    # A restore finishing immediately before rollover is still valid above.
    remaining = float(sql("SELECT extract(epoch FROM date_trunc('hour', now(), 'UTC') + interval '1 hour' - now())"))
    if remaining < 10:
        time.sleep(remaining + 0.2)
    active = {zone: charge(sql, table, zone, persist=True, canonical=True) for zone in zones}
    rows = list(active.values())
    require(len({row["bucket"] for row in rows}) == 1 and
            len({row["legacy_input"] for row in rows}) > 1,
            "Real clock crossed the UTC boundary or fixtures used identical local hours")
    require([(row["prior"], row["charged"]) for row in rows] == [(None, 1), (1, 2), (2, None), (2, None)],
            f"Expected exactly two charges in one UTC hour across all four zones: {active}")
    require(sql(f"SELECT count(*),sum(messages) FROM {table}") == "1|2",
            "Mixed-zone requests left extra charges")
    require(sql(CUTOFF_SQL % LIVE) == cutoff, "The original recovery cutoff changed")
    return {"restore_cutoff": cutoff, "original_guard_requests": live, "past_cutoff_requests": active}


def run():
    docker = local_docker()
    env = {**os.environ, "DOCKER_HOST": docker[-1], "COMPOSE_DISABLE_ENV_FILE": "1",
           "NEXUS_RESTORE_CONTROL_DB": CONTROL, "NEXUS_RESTORE_USER": "inventory_observer",
           "NEXUS_RESTORE_PASSWORD": "unused-by-cleanup"}
    env.pop("DOCKER_CONTEXT", None)
    footer = "-- PostgreSQL database cluster dump complete"
    fixture = snapshot().replace(footer, f"\\connect nx_{LEGACY}\n"
                                 f"GRANT SELECT,INSERT,UPDATE,DELETE ON {LIVE} TO {RUNTIME};\n{footer}")
    ops = ROOT / "ops"
    with isolated_restore(docker, env, ops, fixture) as (project, status, log):
        require(project and status == 0, "SMS quota boundary fixture restore failed: " + log[-600:])

        def sql(query):
            return subprocess.run([*docker, "exec", "-i", "--user", "postgres", project + "-db-1",
                                   "psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-U", "inventory_dump",
                                   "-d", "nx_" + LEGACY], text=True, input=query, stdout=subprocess.PIPE,
                                  check=True, env=env, timeout=15).stdout.strip()

        sql(f"CREATE SCHEMA sms_boundary; GRANT USAGE ON SCHEMA sms_boundary TO {RUNTIME};")
        legacy = legacy_cases(sql)
        canonical = canonical_cases(sql)
    return {"status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
            "restore_script_sha256": hashlib.sha256((ops / "restore.sh").read_bytes()).hexdigest(),
            "quota_migration_sha256": hashlib.sha256((ops / "smsquota/migration.sql").read_bytes()).hexdigest(),
            "maximum_starts_per_hour": 2, "synthetic_cutoff_utc": CUTOFF,
            "legacy_session_hour_cases": legacy, "canonical_real_clock": canonical}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = json.dumps(run(), indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
