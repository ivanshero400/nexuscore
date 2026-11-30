#!/usr/bin/env python3
"""Measure ordinary session reads across two local replicas during an account role change."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
from threading import Condition
import time
from typing import NamedTuple

from load import percentiles, proc_usage
from local_client import Api, Project
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_session_roles import definition, member


SECOND = 1_000_000_000


class Sample(NamedTuple):
    stage: int
    replica: str
    tenant: str
    sent: int
    received: int
    status: int


def wait_until(deadline):
    remaining = deadline - time.monotonic_ns()
    if remaining > 0:
        time.sleep(remaining / SECOND)


class TargetReaders:
    """Drain reads started during the revoked interval before dispatching the grant."""

    def __init__(self):
        self.changed = Condition()
        self.paused = False
        self.pending = 0

    def begin(self):
        with self.changed:
            self.changed.wait_for(lambda: not self.paused)
            self.pending += 1
            return time.monotonic_ns()

    def finish(self):
        with self.changed:
            self.pending -= 1
            if self.paused and not self.pending:
                self.changed.notify_all()

    def grant_boundary(self):
        with self.changed:
            self.paused = True
            try:
                verify(self.changed.wait_for(lambda: not self.pending, timeout=10),
                       "Target requests did not finish before the next role grant")
                return time.monotonic_ns()
            finally:
                self.paused = False
                self.changed.notify_all()


def read_lane(index, base, tenant, token, path, title, origin, target_readers, workload, lanes):
    replica = "A" if index % 2 == 0 else "B"
    samples = []
    stage_start = origin
    with closing(Api(base, token)) as client:
        for rate, seconds in workload:
            for arrival in range(index, rate * seconds, lanes):
                due = stage_start + arrival * SECOND // rate
                wait_until(due)
                # No catch-up queue when this connection cannot keep pace.
                if time.monotonic_ns() >= due + lanes * SECOND // rate:
                    continue
                sent = target_readers.begin() if tenant == "target" else time.monotonic_ns()
                try:
                    status, raw = client.raw("GET", path)
                    received = time.monotonic_ns()
                finally:
                    if tenant == "target":
                        target_readers.finish()
                body = json.loads(raw)
                if status == 200:
                    verify(body == [{"title": title}], f"{tenant} on replica {replica} returned a wrong row or field")
                else:
                    verify(tenant == "target" and status == 403 and body.get("error", {}).get("code") == "forbidden",
                           f"{tenant} on replica {replica} unexpectedly returned HTTP {status}")
                samples.append(Sample(rate, replica, tenant, sent, received, status))
            stage_start += seconds * SECOND
    return samples


def change_role(editor, path, user, grant):
    method = "PUT" if grant else "DELETE"
    role = "seller" if grant else None
    body = {"role": role} if grant else None
    result = editor.call(method, path + "/users/" + user + "/role", body)
    verify(result == {"user_id": user, "role": role}, f"Unexpected {method} membership response")


def views(samples, thresholds):
    revoke_start, revoke_ack, grant_start, grant_ack = thresholds
    breakdown = {key: {} for key in ("A", "B")}
    for s in samples:
        if s.sent >= grant_ack:
            phase = "after_grant_ack"
            expected = 200
        elif s.sent >= grant_start:
            phase = "grant_in_flight"
            expected = None
        elif s.sent >= revoke_ack:
            phase = "after_revoke_ack_before_grant"
            expected = 403
        elif s.received < revoke_start:
            phase = "before_revoke"
            expected = 200
        else:
            phase = "revoke_in_flight"
            expected = None
        if s.tenant == "neighbour":
            expected = 200
        if expected is not None:
            verify(s.status == expected, f"{s.tenant} on {s.replica} returned HTTP {s.status} in {phase}")
        by_tenant = breakdown[s.replica].setdefault(s.tenant, {})
        by_tenant.setdefault(phase, Counter())[str(s.status)] += 1
    for replica in ("A", "B"):
        for tenant in ("target", "neighbour"):
            counts = breakdown[replica].get(tenant, {})
            for phase in ("before_revoke", "after_revoke_ack_before_grant", "after_grant_ack"):
                verify(sum(counts.get(phase, {}).values()) >= 10,
                       f"Insufficient coverage for {tenant} on {replica} during {phase}")
    return breakdown


def run(core, peak_rate=1000, lanes=16):
    workload = ((250, 2), (600, 2), (peak_rate, 3))  # Offered reads per second and stage duration.
    started = datetime.now(timezone.utc).isoformat()
    with private_database_core(core) as fixture, TemporaryDirectory() as mailbox, ExitStack() as stack:
        projects = {}
        for tenant in ("target", "neighbour"):
            p = Project(fixture.base, fixture.admin, "session-traffic-" + tenant)
            stack.callback(p.editor.close)
            stack.callback(p.deploy.close)
            p.provision(definition(True))
            verify(p.editor.call("POST", p.path + "/freeze", {})["mode"] == "production", "Freeze failed")
            projects[tenant] = p
        ids = [p.path.rsplit("/", 1)[1] for p in projects.values()]
        peer, peer_process = fixture.start_passkey_replica(ids, "https://localhost:9443", Path(mailbox))
        bases = (fixture.base, peer)
        actors = {}
        for tenant, p in projects.items():
            user, sessions = member(stack, peer, Path(mailbox), p, fixture.base)
            other, _ = member(stack, peer, Path(mailbox), p, fixture.base)
            for owner, active, title in ((user, True, tenant), (user, False, "draft"), (other, True, "other seller")):
                p.editor.call("POST", p.data("listings"), {"owner": owner, "active": active, "title": title})
            change_role(p.editor, p.path, user, True)
            path = p.data("listings", fields="title")
            for client in sessions:
                verify(client.call("GET", path) == [{"title": tenant}], "Initial scoped read failed")
            actors[tenant] = (user, sessions[0].token, path)
        target = projects["target"]
        peer_editor = stack.enter_context(closing(Api(peer, target.editor.token)))
        guard = TargetReaders()
        before = [proc_usage(process.pid) for process in (fixture.process, peer_process)]
        origin = time.monotonic_ns() + SECOND // 8
        with ThreadPoolExecutor(max_workers=lanes) as pool:
            workers = []
            for lane in range(lanes):
                tenant = "target" if lane % 4 < 2 else "neighbour"
                _, token, path = actors[tenant]
                workers.append(pool.submit(read_lane, lane, bases[lane % 2], tenant, token, path, tenant, origin, guard, workload, lanes))
            wait_until(origin + 5 * SECOND // 2)
            revoke_start = time.monotonic_ns()
            change_role(target.editor, target.path, actors["target"][0], False)
            revoke_ack = time.monotonic_ns()
            wait_until(origin + 9 * SECOND // 2)
            drain_start = time.monotonic_ns()
            grant_start = guard.grant_boundary()
            change_role(peer_editor, target.path, actors["target"][0], True)
            grant_ack = time.monotonic_ns()
            samples = [s for future in workers for s in future.result()]
        after = [proc_usage(process.pid) for process in (fixture.process, peer_process)]
        end = max(max(s.received for s in samples), origin + sum(seconds for _, seconds in workload) * SECOND)
        phases = views(samples, (revoke_start, revoke_ack, grant_start, grant_ack))
        for tenant, (_, token, path) in actors.items():
            for base in bases:
                with closing(Api(base, token)) as client:
                    verify(client.call("GET", path) == [{"title": tenant}], "Final scoped read failed")
        stages = []
        for rate, seconds in workload:
            subset = [s for s in samples if s.stage == rate]
            stages.append({"offered_per_second": rate, "seconds": seconds, "scheduled": rate * seconds,
                           "completed": len(subset), "skipped_arrivals": rate * seconds - len(subset),
                           "http": dict(Counter(s.status for s in subset)),
                           "request_latency_ms": percentiles([(s.received - s.sent) / SECOND for s in subset])})
        elapsed = (end - origin) / SECOND
        return fixture.serialize_report({
            "result": "passed", "started_utc": started, "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
            "frozen_projects": 2, "api_replicas": 2, "verified_accounts": 4, "client_lanes": lanes,
            "elapsed_seconds": round(elapsed, 3), "completed_reads": len(samples),
            "completed_per_second": round(len(samples) / elapsed, 2), "unexpected_responses": 0,
            "http": dict(Counter(s.status for s in samples)), "phases_by_replica_and_project": phases,
            "request_latency_ms": percentiles([(s.received - s.sent) / SECOND for s in samples]), "stages": stages,
            "revoke_dispatch_ms": round((revoke_start - origin) / 1e6, 3),
            "grant_dispatch_ms": round((grant_start - origin) / 1e6, 3),
            "revoke_ack_latency_ms": round((revoke_ack - revoke_start) / 1e6, 3),
            "grant_ack_latency_ms": round((grant_ack - grant_start) / 1e6, 3),
            "target_pregrant_drain_ms": round((grant_start - drain_start) / 1e6, 3),
            "api_cpu_seconds": [round(v["cpu_seconds"] - u["cpu_seconds"], 3) for u, v in zip(before, after)],
            "api_end_rss_bytes": [v["rss_bytes"] for v in after],
        })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--peak-rate", type=int, choices=(1000, 2000), default=1000,
                        help="Offered reads per second during the final three-second stage")
    parser.add_argument("--lanes", type=int, choices=(16, 32, 64), default=16,
                        help="Number of concurrent local client connections")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = run(args.core, args.peak_rate, args.lanes)
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
