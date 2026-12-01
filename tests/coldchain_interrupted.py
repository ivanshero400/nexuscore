"""Interrupt one uncommitted nine-step dispatch on a disposable project's final relation lock."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import re
from secrets import token_hex

from coldchain_contention import TABLES, reconcile, record_dispatch, seed, snapshot
from local_client import Api
from releases import verify
from run_database_recovery import PrivateDatabaseCore
from run_queue_recovery import local_docker
from run_write_fence_recovery import hold_database_lock, observed, query


# Bind the fault to the fixture's lock holder, tenant runtime role, exact SQL
# prefix, and granted write locks on every resource touched in earlier steps.
WAITER = """
SELECT a.pid
FROM pg_catalog.pg_stat_activity a
JOIN pg_catalog.pg_locks w ON w.pid = a.pid
WHERE a.datname = current_database() AND a.usename = 'nr_' || substr(current_database(), 4)
  AND a.state = 'active' AND a.wait_event_type = 'Lock' AND a.wait_event = 'relation'
  AND starts_with(a.query, 'WITH changed AS (INSERT INTO "r_seals" (')
  AND w.locktype = 'relation' AND w.relation = 'app.r_seals'::regclass
  AND w.mode = 'RowExclusiveLock' AND NOT w.granted AND :holder = ANY(pg_blocking_pids(a.pid))
  AND (SELECT count(DISTINCT h.relation)
       FROM pg_catalog.pg_locks h
       JOIN pg_catalog.pg_class c ON c.oid = h.relation
       WHERE h.pid = a.pid AND h.database = w.database AND h.locktype = 'relation'
         AND h.granted AND h.mode = 'RowExclusiveLock' AND c.relnamespace = 'app'::regnamespace
         AND c.relname IN ('r_orders','r_lots','r_lanes','r_accounts','r_shipments',
                           'r_ledger','r_manifests','r_inspections')) = 8
"""


def run_interrupted(fixture, project, ops_token):
    project_id = project.path.rsplit("/", 1)[1]
    verify(isinstance(fixture, PrivateDatabaseCore) and project.base == fixture.base
           and re.fullmatch(r"[a-f0-9]{64}", fixture.container) and re.fullmatch(r"[a-f0-9]{24}", project_id),
           "Final-step interruption requires a disposable local database fixture and its project")
    psql = [*local_docker(), "exec", "-i", fixture.container, "psql", "-XqAtw", "-v", "ON_ERROR_STOP=1",
            "-U", "postgres", "-d", "nx_" + project_id]
    expected = snapshot(project, project.editor)
    body, = seed(project, expected, "interrupted-" + token_hex(8), count=1, slots=1)
    headers = {"Idempotency-Key": token_hex(16)}
    route = project.path + "/operations/dispatch"
    origin, process = fixture.start_replica()
    with closing(Api(origin, ops_token)) as issuing, ThreadPoolExecutor(max_workers=1) as pool:
        with hold_database_lock(psql, "SET LOCAL lock_timeout='1s'; LOCK TABLE app.r_seals IN SHARE MODE; "
                                      "SELECT pg_backend_pid();") as holder:
            pending = pool.submit(issuing.raw, "POST", route, body, headers)
            writer = observed(psql, WAITER, pending, holder=holder)
            before = project.editor.call("GET", project.data("orders", body["order"]))
            verify(before == expected["orders"][body["order"]], "Uncommitted order change visible to API reader")
            terminated = query(psql, "SELECT pg_terminate_backend(pid,2000) FROM (" + WAITER
                               + ") AS gated WHERE pid = :writer;", holder=holder, writer=writer)
            verify(terminated == "t", "Could not terminate the identified final-step database session")
            status, content = pending.result(timeout=5)
            verify(500 <= status < 600 and process.poll() is None, "Interrupted dispatch had unexpected outcome")
            error = json.loads(content)["error"]["code"]
            verify(isinstance(error, str) and error, "Interrupted dispatch lacked a structured error code")

        # Compare all existing rows and all effects through both public API processes.
        reconcile(project, (fixture.base, origin), expected)
        with closing(Api(fixture.base, ops_token)) as survivor:
            receipt = survivor.call("POST", route, body, expect=(200,), headers=headers)
        replay = issuing.call("POST", route, body, expect=(200,), headers=headers)
        verify(receipt == replay, "Replay after interruption returned another dispatch receipt")
        record_dispatch(expected, body, receipt)
        reconcile(project, (fixture.base, origin), expected)

    return {"waited_on": "app.r_seals", "waiter_mode": "RowExclusiveLock", "earlier_write_locks": 8,
            "fault": "one PostgreSQL backend terminated before commit", "http_status": status, "error_code": error,
            "uncommitted_order_hidden": True, "rollback_reconciled_tables": len(TABLES),
            "retry_commits": 1, "same_key_replay_identical": True,
            "post_retry_reconciled_tables": len(TABLES), "replicas_checked": 2}
