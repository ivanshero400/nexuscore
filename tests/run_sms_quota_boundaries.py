#!/usr/bin/env python3
"""Check SMS quota boundaries with the shipped logical restore and PostgreSQL runtime role."""

import argparse
import hashlib
from datetime import datetime, timezone
import json
import math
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


def synthetic_cases(sql):
    # Copy the installed trigger and table structure. Only its relation and its
    # cutoff change. The restored table and its live guard stay untouched.
    sql(f"""
        SET search_path TO pg_catalog;
        CREATE SCHEMA sms_boundary;
        CREATE TABLE {SYNTHETIC} (LIKE {LIVE} INCLUDING ALL);
        INSERT INTO {SYNTHETIC} VALUES ('2025-11-02 05:00Z',1),('2025-11-02 06:00Z',1),
                                      ('2025-11-02 05:30Z',1),('2025-11-02 06:15Z',1);
        GRANT USAGE ON SCHEMA sms_boundary TO {RUNTIME};
        GRANT SELECT,INSERT,UPDATE,DELETE ON {SYNTHETIC} TO {RUNTIME};
        DO $copy$
        DECLARE installed text; source_cutoff text := ({CUTOFF_SQL % LIVE});
        BEGIN
            SELECT pg_get_triggerdef(oid) INTO STRICT installed FROM pg_trigger
                WHERE tgrelid='{LIVE}'::regclass AND tgname='guard_recovery_sms_hour';
            EXECUTE replace(replace(installed, ' ON {LIVE} ', ' ON {SYNTHETIC} '),
                            quote_literal(source_cutoff), quote_literal('{CUTOFF}'));
        END;
        $copy$;
    """)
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


def charge(sql, table, zone, instant="now()", *, persist=False):
    bucket = f"date_trunc('hour', {instant})"
    # Same cleanup, conflict target, increment, limit test and returning value
    # as phone_start. Only the deterministic cases replace the transaction clock.
    result = sql(f"""
        BEGIN;
        SET LOCAL ROLE {RUNTIME};
        SET LOCAL TIME ZONE '{zone}';
        SELECT coalesce((SELECT messages FROM {table} WHERE hour={bucket}),-1) AS prior
        \\gset
        DELETE FROM {table} WHERE hour<{bucket};
        WITH charge AS (
            INSERT INTO {table}(hour,messages) VALUES({bucket},1)
            ON CONFLICT(hour) DO UPDATE SET messages={table}.messages+1
                WHERE {table}.messages<2 RETURNING messages
        ) SELECT count(*)=1 AS admitted, coalesce(max(messages),0) AS charged FROM charge
        \\gset
        SELECT json_build_object(
            'bucket',to_char({bucket} AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS"Z"'),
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


def live_transition(sql):
    def as_epoch(timestamp):
        return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()

    cutoff = sql(CUTOFF_SQL % LIVE)
    require(bool(cutoff), "Restored tenant lacks its quota cutoff")
    # PostgreSQL POSIX zones express offsets west of UTC in whole minutes.
    # Pick the first minute boundary that leaves time to observe the denial.
    now = float(sql("SELECT extract(epoch FROM clock_timestamp())"))
    rollover = math.ceil((now + 15) / 60) * 60
    minutes = rollover % 3600 // 60
    zone = f"NXC0:{minutes:02d}"
    require(rollover - 3600 <= as_epoch(cutoff) < rollover, "Restore took longer than one budget window")
    before = charge(sql, LIVE, zone, persist=True)
    require(as_epoch(before["bucket"]) == rollover - 3600 and before["prior"] is None and before["charged"] is None,
            f"Real in-progress hour admitted a charge: {before}")
    # Take the time from the same server that admits quota charges.
    remaining = rollover - float(sql("SELECT extract(epoch FROM clock_timestamp())"))
    require(0 < remaining <= 75, "Missed the selected real hour boundary before waiting")
    time.sleep(min(remaining, 60))
    remaining = rollover - float(sql("SELECT extract(epoch FROM clock_timestamp())"))
    require(remaining <= 16, "Database clock did not advance to the selected boundary")
    if remaining >= 0:
        time.sleep(remaining + 0.25)
    after = [charge(sql, LIVE, zone, persist=True) for _ in range(3)]
    require(all(as_epoch(row["bucket"]) == rollover for row in after)
            and [(row["prior"], row["charged"]) for row in after] == [(None, 1), (1, 2), (2, None)],
            f"Expected exactly two charges after real rollover: {after}")
    require(sql(CUTOFF_SQL % LIVE) == cutoff, "Live cutoff changed")
    return {"zone": zone, "restore_cutoff": cutoff, "real_boundary_utc": after[0]["bucket"],
            "before": before, "after": after}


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

        cases = synthetic_cases(sql)
        live = live_transition(sql)
    return {"status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
            "restore_script_sha256": hashlib.sha256((ops / "restore.sh").read_bytes()).hexdigest(),
            "maximum_starts_per_hour": 2, "synthetic_cutoff_utc": CUTOFF,
            "synthetic_cases": cases, "live_transition": live}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = json.dumps(run(), indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
