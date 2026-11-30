"""Observe or interrupt a disposable release after real DDL, at its uncommitted receipt insert."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import http.client
import re
import selectors
import signal
import subprocess
import time

from releases import verify
from run_database_recovery import PrivateDatabaseCore
from run_function_parent_loss import milliseconds, verified_issuer
from run_queue_recovery import local_docker
from run_worker_recovery import exited


# All three locks must belong to the identified participants in THIS database.
# The app relation lock is independent evidence that validation and real DDL
# have already completed in the transaction that is trying to write the receipt.
GATE = """
SELECT a.pid, (extract(epoch FROM clock_timestamp() - w.waitstart) * 1000)::bigint
FROM pg_stat_activity a
JOIN pg_locks w ON w.pid = a.pid
JOIN pg_locks h ON h.database = w.database AND h.relation = w.relation
WHERE a.datname = current_database() AND a.usename = 'nm_' || substr(current_database(), 4)
  AND a.state = 'active' AND a.wait_event_type = 'Lock' AND a.wait_event = 'relation'
  AND a.query = 'INSERT INTO nexus.receipts(digest,version) VALUES($1,$2)'
  AND w.locktype = 'relation' AND w.mode = 'RowExclusiveLock' AND NOT w.granted
  AND w.relation = 'nexus.receipts'::regclass AND w.waitstart IS NOT NULL
  AND h.locktype = 'relation' AND h.mode = 'ShareLock' AND h.granted
  AND h.pid = :holder AND h.pid = ANY(pg_blocking_pids(a.pid))
  AND EXISTS (SELECT 1 FROM pg_locks d JOIN pg_class c ON c.oid = d.relation
              WHERE d.pid = a.pid AND d.database = w.database AND d.locktype = 'relation'
                AND d.granted AND d.mode = 'AccessExclusiveLock' AND c.relkind = 'r'
                AND c.relnamespace = 'app'::regnamespace AND left(c.relname, 2) = 'r_')
LIMIT 2;
"""


@contextmanager
def hold_receipts(psql):
    with subprocess.Popen(psql, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, bufsize=1) as holder:
        try:
            holder.stdin.write("BEGIN; SET LOCAL lock_timeout='1s'; SET LOCAL statement_timeout='2s'; "
                               "SET LOCAL idle_in_transaction_session_timeout='12s'; "
                               "LOCK TABLE nexus.receipts IN SHARE MODE; SELECT pg_backend_pid();\n")
            holder.stdin.flush()
            with selectors.DefaultSelector() as ready:
                ready.register(holder.stdout, selectors.EVENT_READ)
                verify(ready.select(timeout=4), "Timed out acquiring the disposable receipt lock")
                line = holder.stdout.readline().strip()
            verify(re.fullmatch(r"[1-9][0-9]{0,9}", line), "Could not acquire the disposable receipt lock")
            yield int(line)
        finally:
            holder.communicate(input="ROLLBACK;\n\\q\n", timeout=15)
            verify(holder.returncode == 0, "Disposable receipt lock session failed to finish cleanly")


def receipt_wait(psql, holder):
    probe = subprocess.run([*psql, "-v", f"holder={holder}"], input=GATE, text=True,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2)
    verify(probe.returncode == 0, "Could not inspect disposable release lock state")
    row = probe.stdout.strip()
    if not row:
        return None
    verify(re.fullmatch(r"[1-9][0-9]{0,9}\|[0-9]{1,10}", row),
           "Expected one blocked receipt writer with an app table DDL lock")
    return tuple(map(int, row.split("|")))


@contextmanager
def pending_receipt_gate(fixture, project_id):
    """Yield wait_for_insert(pending_future). Repeat to verify the same live waiter."""
    verify(isinstance(fixture, PrivateDatabaseCore) and re.fullmatch(r"[a-f0-9]{64}", fixture.container)
           and re.fullmatch(r"[a-f0-9]{24}", project_id), "Expected a disposable database and project ID")
    psql = [*local_docker(), "exec", "-i", fixture.container, "psql", "-XqAt", "-w", "-v",
            "ON_ERROR_STOP=1", "-U", "postgres", "-d", "nx_" + project_id]

    with hold_receipts(psql) as holder:
        writer = None

        def wait_for_insert(pending_future):
            nonlocal writer
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline and not pending_future.done():
                checking = time.monotonic()
                wait = receipt_wait(psql, holder)
                if wait:
                    pid, wait_ms = wait
                    # The target's 5s server lock timeout must be comfortably ahead.
                    verify((writer is None or pid == writer) and not pending_future.done()
                           and wait_ms + 1000 * (time.monotonic() - checking) < 4000,
                           "Receipt writer changed, finished or approached its lock timeout")
                    writer = pid
                    return
                verify(writer is None, "The observed receipt writer lost its lock wait")
                time.sleep(0.025)
            raise AssertionError("Target release did not remain pending at its transactional receipt insert")

        yield wait_for_insert


def interrupt_receipt_commit(fixture, project_id, core, issuer, submit, observe_receipt):
    """submit() returns (status, body); peer observe_receipt() returns 404 or (404, body)."""
    with (verified_issuer(issuer, core) as core_fd, ThreadPoolExecutor(max_workers=1) as requests,
          pending_receipt_gate(fixture, project_id) as wait_for_insert):
        dispatched = time.monotonic()
        request = requests.submit(submit)
        wait_for_insert(request)
        observed = time.monotonic()
        response = observe_receipt()
        status = response[0] if isinstance(response, tuple) else response
        verify(status == 404, "Peer observed a receipt before the target transaction committed")
        wait_for_insert(request)
        verify(issuer.poll() is None, "Private issuer already exited before interruption")
        sent = time.monotonic()
        signal.pidfd_send_signal(core_fd, signal.SIGKILL)
        verify(exited(core_fd, 2000) and issuer.wait(timeout=1) == -signal.SIGKILL,
               "Private issuer did not exit on SIGKILL")
        stopped = time.monotonic()
        try:
            request.result(timeout=3)
        except (http.client.RemoteDisconnected, ConnectionResetError, ConnectionAbortedError, BrokenPipeError) as exc:
            transport = type(exc).__name__
        else:
            raise AssertionError("Interrupted release returned an HTTP response")
        return {"boundary": "Uncommitted release at receipt insert after real project table DDL",
                "receipt_waiter_lock": "RowExclusiveLock", "receipt_holder_lock": "ShareLock",
                "app_table_ddl_lock": "AccessExclusiveLock", "same_waiter_after_peer_read": True,
                "peer_receipt_status": status, "issuer_signal": "SIGKILL",
                "issuer_signal_via": "verified direct-child pidfd",
                "client_http_status": None, "client_transport_exception": transport,
                "dispatch_to_observed_gate_ms": milliseconds(observed, dispatched),
                "observed_gate_to_signal_ms": milliseconds(sent, observed),
                "signal_to_observed_issuer_exit_ms": milliseconds(stopped, sent)}
