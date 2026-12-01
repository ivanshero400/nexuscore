#!/usr/bin/env python3
"""Drain a legacy writer, lose the fence acknowledgment, and recover two real native API versions."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
import hashlib
import http.client
import json
from pathlib import Path
import re
import selectors
import signal
import subprocess
import tempfile
import time
from uuid import UUID

from local_client import Api, Project
from lost_response import drop_committed_response
from release_recovery import added, sign
from releases import verify
from restart import stop
from run_database_recovery import executable, interrupt, private_database_core
from run_php_fpm_catalog import wait_for
from run_queue_recovery import local_docker, wait_database


SPEC = {"resources": [{"name": "items", "fields": [{"name": "stock", "type": "integer", "required": True}]}]}
INITIAL = {"active": False, "generation": 0, "definition_version": 0, "definition_digest": "", "fence_id": ""}


def query(psql, sql, **values):
    variables = [argument for key, value in values.items() for argument in ("-v", f"{key}={value}")]
    return subprocess.check_output([*psql, *variables], input=sql, text=True, timeout=5).strip()


@contextmanager
def hold_database_lock(psql, statement):
    with subprocess.Popen(psql, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, bufsize=1) as holder:
        try:
            holder.stdin.write("BEGIN; SET LOCAL idle_in_transaction_session_timeout='15s'; "
                               + statement + "\n")
            holder.stdin.flush()
            with selectors.DefaultSelector() as ready:
                ready.register(holder.stdout, selectors.EVENT_READ)
                verify(ready.select(timeout=4), "Could not acquire the fixture lock")
                pid = holder.stdout.readline().strip()
            verify(re.fullmatch(r"[1-9][0-9]*", pid), "Expected a disposable lock holder")
            yield int(pid)
        finally:
            holder.communicate(input="ROLLBACK;\n", timeout=5)
            verify(holder.returncode == 0, "Fixture database lock could not be released")


# Observe the real old API transaction with the tenant shared lock and the row wait.
LEGACY_WRITER = """
SELECT a.pid FROM pg_catalog.pg_stat_activity a JOIN pg_catalog.pg_locks l ON l.pid = a.pid
WHERE a.datname = current_database() AND a.usename = 'nr_' || substr(current_database(), 4)
  AND a.wait_event_type = 'Lock' AND :holder = ANY(pg_catalog.pg_blocking_pids(a.pid))
  AND l.locktype = 'advisory' AND l.classid = 0 AND l.objid = 691142 AND l.objsubid = 1
  AND l.mode = 'ShareLock' AND l.granted;
"""

# An exclusive request behind precisely that writer proves the new transition drains
# existing writes. Time delays alone cannot demonstrate that both transactions arrived.
TRANSITION_WAITER = """
SELECT a.pid FROM pg_catalog.pg_stat_activity a JOIN pg_catalog.pg_locks l ON l.pid = a.pid
WHERE a.datname = current_database() AND :writer = ANY(pg_catalog.pg_blocking_pids(a.pid))
  AND l.locktype = 'advisory' AND l.classid = 0 AND l.objid = 691142 AND l.objsubid = 1
  AND l.mode = 'ExclusiveLock' AND NOT l.granted AND l.waitstart IS NOT NULL;
"""


PARTIAL_INSTALL = """
SELECT a.pid FROM pg_catalog.pg_stat_activity a JOIN pg_catalog.pg_locks w ON w.pid = a.pid
WHERE a.datname = current_database() AND :holder = ANY(pg_catalog.pg_blocking_pids(a.pid))
  AND w.locktype = 'relation' AND w.relation = 'nexus.state'::regclass
  AND w.mode = 'ShareRowExclusiveLock' AND NOT w.granted
  AND EXISTS(SELECT FROM pg_catalog.pg_locks d WHERE d.pid = a.pid AND d.locktype = 'relation'
             AND d.relation = 'app.r_items'::regclass AND d.mode = 'ShareRowExclusiveLock' AND d.granted)
  AND EXISTS(SELECT FROM pg_catalog.pg_locks g WHERE g.pid = a.pid AND g.locktype = 'advisory'
             AND g.classid = 0 AND g.objid = 691142 AND g.objsubid = 1 AND g.mode = 'ExclusiveLock' AND g.granted);
"""


def observed(psql, sql, pending, **values):
    def probe():
        verify(not pending.done(), "HTTP request returned before its database lock was observed")
        return query(psql, sql, **values)
    pid = wait_for(probe, "Expected PostgreSQL lock wait was not observed", 3)
    verify(re.fullmatch(r"[1-9][0-9]*", pid), "Expected one exact database lock waiter")
    return int(pid)


def transition(state, generation, active):
    return {"active": active, "expected_generation": generation,
            "definition_version": state["version"], "definition_digest": state["digest"]}


def expect_state(response, body):
    expected = {k: body[k] for k in ("active", "definition_version", "definition_digest")}
    expected["generation"] = body["expected_generation"] + 1
    if body["active"]:
        value = response.get("fence_id")
        verify(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value),
               "Acquisition returned an invalid fence identity")
        expected["fence_id"] = value
    else:
        expected["fence_id"] = ""
    verify(response == expected, "Unexpected persisted write fence generation or frozen definition")
    return expected


def rejected(api, method, path, body, *, legacy=False, code="project_write_fenced"):
    status, content = api.raw(method, path, body)
    error = json.loads(content)
    if legacy:
        verify(status in (409, 500) and isinstance(error.get("error", {}).get("code"), str),
               "The legacy replica accepted a fenced mutation or reported an unexpected error")
    else:
        verify(status == 409 and error.get("error", {}).get("code") == code,
               f"Expected HTTP 409 {code}, got {status} {error.get('error', {}).get('code')}")
    return {"http": status, "code": error["error"]["code"]}


def interrupt_install(psql, issuer, editor, path, body):
    # Hold the *second* guard target. The issuing transaction already holds the
    # native stock-table CREATE TRIGGER lock before it waits on the state relation.
    with ThreadPoolExecutor(max_workers=1) as pool:
        with hold_database_lock(psql, "LOCK TABLE nexus.state IN ROW EXCLUSIVE MODE; SELECT pg_backend_pid();") as holder:
            pending = pool.submit(editor.raw, "PUT", path, body)
            observed(psql, PARTIAL_INSTALL, pending, holder=holder)
            issuer.kill()
            verify(issuer.wait(timeout=3) == -signal.SIGKILL, "Private issuing API did not exit on SIGKILL")
        try:
            pending.result(timeout=8)
        except (http.client.RemoteDisconnected, ConnectionResetError, ConnectionAbortedError, BrokenPipeError) as exc:
            return type(exc).__name__
        raise AssertionError("Killed transition returned a committed HTTP acknowledgment")


def drain(project, psql, candidate, row, body):
    path = project.path + "/write-fence"
    with ThreadPoolExecutor(max_workers=2) as pool:
        row_lock = f"SELECT pg_backend_pid() FROM app.r_items WHERE id='{UUID(row)}' FOR UPDATE;"
        with hold_database_lock(psql, row_lock) as holder:
            earlier = pool.submit(project.editor.call, "PATCH", project.data("items", row), {"stock": 8})
            writer = observed(psql, LEGACY_WRITER, earlier, holder=holder)
            started = time.monotonic()
            # The relay observes the real response for this drill and then closes the
            # caller's connection without delivering it. Recovery uses a normal GET.
            acquired = pool.submit(drop_committed_response, candidate, project.editor.token, path, body, method="PUT")
            observed(psql, TRANSITION_WAITER, acquired, writer=writer)
            verify(not earlier.done() and not acquired.done(), "Both requests must be in flight at release")
        verify(earlier.result(timeout=8)["stock"] == 8, "Legacy writer failed to commit its admitted update")
        confirmed = expect_state(acquired.result(timeout=8), body)
    return confirmed, round((time.monotonic() - started) * 1000, 3)


def exercise(fixture, previous, current, signer, key, work):
    docker = local_docker()
    with ExitStack() as stack:
        def client(base, token):
            return stack.enter_context(closing(Api(base, token)))

        def provision(label):
            p = Project(fixture.base, fixture.admin, label)
            stack.callback(p.editor.close)
            stack.callback(p.deploy.close)
            p.provision(SPEC)
            p.editor.call("POST", p.path + "/freeze", {})
            return p

        primary, neighbor = provision("handover"), provision("independent")
        pid = primary.path.rsplit("/", 1)[1]
        verify(re.fullmatch(r"[0-9a-f]{24}", pid), "Unexpected private project ID")
        psql = [*docker, "exec", "-i", fixture.container, "psql", "-XqAtw", "-v", "ON_ERROR_STOP=1",
                "-U", "postgres", "-d", "nx_" + pid]
        old = primary.editor
        row = old.call("POST", primary.data("items"), {"stock": 10})["id"]
        item = primary.data("items", row)
        original = old.call("GET", primary.path + "/schema")
        envelope = sign(signer, key, work, "update", pid, original, added(original["spec"], "label"))
        schema = primary.path + "/schema"
        fence = primary.path + "/write-fence"
        releases = primary.path + "/releases"
        col = ("SELECT EXISTS(SELECT FROM information_schema.columns WHERE table_schema='app' "
               "AND table_name='r_items' AND column_name='label');")

        verify(query(psql, "SELECT to_regclass('nexus.write_fence') IS NULL;") == "t",
               "The pre-upgrade database must originate from the supplied legacy binary")
        base, issuer = fixture.start_replica()
        editor = client(base, old.token)
        verify(query(psql, "SELECT to_regclass('nexus.write_fence') IS NOT NULL;") == "t"
               and editor.call("GET", fence) == INITIAL and editor.call("GET", schema) == original,
               "Upgrade failed to preserve the definition or initialize an inactive fence")
        hold = transition(original, 0, True)
        transport = interrupt_install(psql, issuer, editor, fence, hold)
        base, issuer = fixture.start_replica()
        editor = client(base, old.token)
        deploy = client(base, primary.deploy.token)
        verify(editor.call("GET", fence) == INITIAL and
               query(psql, "SELECT count(*) FROM pg_trigger WHERE tgname='nexus_write_fence';") == "0" and
               old.call("PATCH", item, {"stock": 10})["stock"] == 10,
               "Interrupted acquisition left partial native guards or a spurious generation")
        active, drain_ms = drain(primary, psql, base, row, hold)
        verify(editor.call("GET", fence) == active, "Recovery GET did not resolve the lost control response")
        rejected(editor, "PUT", fence, hold, code="fence_conflict")
        outcomes = {}
        for label, peer, deployer, legacy in (("previous", old, primary.deploy, True), ("current", editor, deploy, False)):
            outcomes[label] = {"patch": rejected(peer, "PATCH", item, {"stock": 7}, legacy=legacy),
                               "signed_release": rejected(deployer, "POST", releases, envelope, legacy=legacy)}
            verify(peer.call("GET", item)["stock"] == 8 and peer.call("GET", schema) == original
                   and query(psql, col) == "f", "A rejected write or transactional DDL leaked into the source")
        adjacent = neighbor.editor.call("POST", neighbor.data("items"), {"stock": 5})
        independently = client(base, neighbor.editor.token)
        verify(independently.call("GET", neighbor.path + "/write-fence") == INITIAL
               and independently.call("PATCH", neighbor.data("items", adjacent["id"]), {"stock": 4})["stock"] == 4,
               "Primary fence affected the independently writable neighbor")

        stop(issuer)
        fixture.crash()
        fixture.start_database()
        wait_database(docker, fixture.container)
        restarted, _ = fixture.start_replica()
        peer = client(restarted, old.token)
        verify(peer.call("GET", fence) == active and peer.call("GET", item)["stock"] == 8,
               "Acknowledged generation or business data was lost in source crash recovery")
        rejected(peer, "PATCH", item, {"stock": 7})
        reopen = {**transition(original, 1, False), "fence_id": active["fence_id"]}
        released = expect_state(peer.call("PUT", fence, reopen), reopen)
        verify(peer.call("PATCH", item, {"stock": 7})["stock"] == 7,
               "Authorized release failed to restore ordinary mutations")
        # The exact previously rejected signed DDL now succeeds, proving the earlier
        # rejection protected live source state rather than being an invalid signer's failure.
        release = client(restarted, primary.deploy.token).call("POST", releases, envelope)
        changed = peer.call("GET", schema)
        verify(release["version"] == changed["version"] == original["version"] + 1 and query(psql, col) == "t",
               "Post-release signed migration failed to install its original new field")
        rejected(peer, "PUT", fence, transition(original, 2, True), code="fence_conflict")
        resumed = transition(changed, 2, True)
        again = expect_state(peer.call("PUT", fence, resumed), resumed)
        verify(again["fence_id"] != active["fence_id"], "Reacquisition reused a previous fence identity")
        # Try each stale component independently. A failed release must not
        # weaken the active fence even if every other field is current.
        stale_generation = {**transition(changed, 1, False), "fence_id": again["fence_id"]}
        stale_identity = {**transition(changed, 3, False), "fence_id": active["fence_id"]}
        stale_gen_reply = rejected(peer, "PUT", fence, stale_generation, code="fence_conflict")
        stale_id_reply = rejected(peer, "PUT", fence, stale_identity, code="fence_conflict")
        verify(peer.call("GET", fence) == again and peer.call("GET", item)["stock"] == 7,
               "Stale release reopened writes on a later generation")
        rejected(peer, "PATCH", item, {"stock": 6})
        logs = [entry["event"] for entry in peer.call("GET", primary.path + "/audit")]
        verify(logs.count("write_fence.acquired") == 2 and logs.count("write_fence.released") == 1,
               "Audit trail omitted a transition or recorded a rejected attempt as a success")
    return {"result": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
            "previous_core_sha256": hashlib.sha256(Path(previous).read_bytes()).hexdigest(),
            "current_core_sha256": hashlib.sha256(Path(current).read_bytes()).hexdigest(),
            "old_database_upgraded_in_place": True,
            "interrupted_partial_install": {"issuer_signal": "SIGKILL", "client_transport_exception": transport,
                                            "in_progress_resource_ddl_lock": "ShareRowExclusiveLock",
                                            "persisted_generation": 0, "remaining_guards": 0, "legacy_patch_http": 200},
            "previous_writer_held_tenant_shared_lock": True,
            "transition_waited_for_previous_writer": True, "acquire_to_lost_reply_ms": drain_ms,
            "pre_upgrade_stock": 10, "last_acknowledged_legacy_stock": 8,
            "lost_put_reply_recovered_via_get": True, "repeat_acquire_http": 409,
            "held_fence_http": outcomes, "signed_ddl_rolled_back_on_both_peers": True,
            "unfenced_neighbor_stock": 4, "postgres_sigkill_and_api_restart": True,
            "persisted_generation_after_restart": active["generation"], "persisted_stock_after_restart": 8,
            "release_generation": released["generation"], "reacquired_generation": again["generation"],
            "old_definition_acquire_http": 409, "distinct_fence_ids_on_reacquire": True,
            "stale_release_http": stale_gen_reply["http"], "current_generation_wrong_fence_id": stale_id_reply,
            "final_stock": 7, "signed_release_applied_after_reopen": True,
            "audit_transitions": {"acquired": 2, "released": 1}}


def run(args):
    verify(not Path(args.core).samefile(args.previous_core), "Supply two distinct core versions")
    with tempfile.TemporaryDirectory(prefix="nexus-handoff-recovery-") as tmp:
        work = Path(tmp)
        key, public = work / "signer.key", work / "signer.pub"
        subprocess.run([args.signer, "keygen", "-private", key, "-public", public], check=True, timeout=10,
                       stdout=subprocess.DEVNULL)
        with private_database_core(args.core, provision_core=args.previous_core, release_public_key=public) as fixture:
            return fixture.serialize_report(exercise(fixture, args.previous_core, args.core, args.signer, key, work))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--previous-core", required=True, type=executable)
    parser.add_argument("--signer", required=True, type=executable)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = run(args)
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
