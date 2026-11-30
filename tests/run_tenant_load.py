#!/usr/bin/env python3
"""Measure the effect of one tenant's HTTP load and project quota on another tenant."""

import argparse
from collections import Counter
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import http.client
import json
import multiprocessing
from pathlib import Path
import signal
import sys
import time

import load
from local_client import Api, Project, local_address
from run_database_recovery import executable, interrupt, private_database_core
from run_soak import verify_rows


QUOTA = 120
SPEC = {"resources": [{"name": "items", "fields": [
    {"name": "label", "type": "text", "required": True}]}]}


@dataclass(frozen=True)
class Target:
    """The child receives only the data routes and its own scoped writer credential."""
    base: str
    path: str
    seed_id: str
    token: str = field(repr=False)

    def data(self, resource, record=None, **params):
        return Project.data(self, resource, record, **params)


def run_generator(conn, target, rate, seconds, workers, pg_container):
    # Each thread owns one client. Record timestamps and acknowledged row IDs locally;
    # the generators never synchronize with one another on the request path.
    clients = []

    class ObservedApi(Api):
        def __init__(self, *args):
            super().__init__(*args)
            self.first = None
            self.last = None
            self.bins = Counter()
            self.acknowledged = []
            self.quota_denials = 0
            self.invalid_responses = 0
            clients.append(self)

        def raw(self, method, path, body=None, headers=None):
            now = time.monotonic()
            self.bins[int(now - scheduled)] += 1
            if self.first is None:
                self.first = now
            self.last = now
            status, content = super().raw(method, path, body, headers)
            try:
                if method == "POST" and status == 200:
                    self.acknowledged.append((json.loads(content)["id"], body["label"]))
                elif status == 429 and json.loads(content)["error"]["code"] == "rate_limited":
                    self.quota_denials += 1
            except (KeyError, ValueError, TypeError):
                self.invalid_responses += 1
            return status, content

    try:
        conn.send(("ready", None))
        if not conn.poll(20):
            raise TimeoutError("Synchronized start timed out")
        scheduled = conn.recv()
        time.sleep(max(0, scheduled - time.monotonic()))
        result = load.stage(target, target.token, target.seed_id, rate, seconds, workers, None,
                            pg_container, client_factory=ObservedApi)
        active = [client for client in clients if client.first is not None]
        if not active or any(client.invalid_responses for client in active):
            raise AssertionError("Missing dispatches or malformed acknowledgments")
        counts = Counter()
        for client in active:
            counts.update(client.bins)
        result.update({
            "first_dispatch_offset_ms": round(1000 * (min(c.first for c in active) - scheduled), 3),
            "last_dispatch_offset_ms": round(1000 * (max(c.last for c in active) - scheduled), 3),
            "request_starts_per_second": [counts[i] for i in range(max(counts) + 1)],
            "rate_limited_code_count": sum(c.quota_denials for c in active),
        })
        rows = [row for client in active for row in client.acknowledged]
        conn.send(("result", (result, rows)))
    except Exception as exc:
        # The parent includes the tenant/stage name. Never transmit request data on failure.
        conn.send(("failed", type(exc).__name__))
    finally:
        conn.close()


def receive(conn, deadline, label, expected):
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not conn.poll(remaining):
        raise RuntimeError(f"{label} generator timed out waiting for {expected}")
    try:
        tag, payload = conn.recv()
    except EOFError:
        raise RuntimeError(f"{label} generator exited before {expected}") from None
    if tag != expected:
        raise RuntimeError(f"{label} generator failed before {expected} ({tag})")
    return payload


def stop_generator(process):
    # On cancellation the non-daemon HTTP worker threads may be blocked on a socket.
    if process.is_alive():
        process.terminate()
    process.join(2)
    if process.is_alive():
        process.kill()
        process.join(3)
    if process.is_alive():
        raise RuntimeError("Could not stop the local load generator")
    process.close()


def measure(targets, rates, seconds, workers, fixture, known_rows, limited):
    ctx = multiprocessing.get_context("spawn")
    processes = {}
    with ExitStack() as cleanup:
        for name, rate in rates.items():
            parent, child = ctx.Pipe()
            cleanup.callback(parent.close)
            cleanup.callback(child.close)
            process = ctx.Process(target=run_generator, args=(child, targets[name], rate, seconds, workers, fixture.container))
            process.start()
            cleanup.callback(stop_generator, process)
            child.close()
            processes[name] = (parent, process)
        deadline = time.monotonic() + 20
        for name, (conn, _) in processes.items():
            receive(conn, deadline, name, "ready")
        scheduled = time.monotonic() + 0.25
        measurement_start = time.monotonic()
        before = load.proc_usage(fixture.process.pid)
        for conn, _ in processes.values():
            conn.send(scheduled)
        samples = {}
        for name, (conn, process) in processes.items():
            result, rows = receive(conn, scheduled + seconds + 45, name, "result")
            process.join(3)
            if process.exitcode != 0:
                raise RuntimeError(f"{name} generator did not exit cleanly")
            if result["project_db_sampling_error"] is not None or not result["project_db_connection_samples"]:
                raise AssertionError(f"No usable PostgreSQL telemetry for {name}")
            # Core CPU and memory belong to the shared process, reported once per stage.
            for key in ("server_cpu_cores", "server_start_rss_bytes", "server_end_rss_bytes", "server_peak_sampled_rss_bytes"):
                result.pop(key)
            successes = result["status_counts"].get("200", 0)
            rejected = result["http_429_count"]
            permitted_denials = limited and name == "pressure"
            if (result["dispatched"] != successes + rejected or
                    result["offered"] != result["dispatched"] + result["generator_dropped"] or
                    sum(result["request_starts_per_second"]) != result["dispatched"] or
                    rejected != result["rate_limited_code_count"] or
                    (permitted_denials and (successes != QUOTA or not rejected)) or
                    (not permitted_denials and (rejected or not successes))):
                raise AssertionError(f"Unexpected {name} response or rate-limit counts: {result['status_counts']}")
            if len(rows) != result["successful_insert_count"]:
                raise AssertionError(f"{name} write acknowledgments disagree with load counters")
            for row_id, label in rows:
                if row_id in known_rows[name]:
                    raise AssertionError(f"{name} reused a record ID")
                known_rows[name][row_id] = label
            samples[name] = result
        after = load.proc_usage(fixture.process.pid)
        measured = time.monotonic() - measurement_start
    first = max(sample["first_dispatch_offset_ms"] for sample in samples.values())
    last = min(sample["last_dispatch_offset_ms"] for sample in samples.values())
    overlap = round(max(0, last - first) / 1000, 3)
    common_bins = sum(all(i < len(s["request_starts_per_second"]) and s["request_starts_per_second"][i]
                          for s in samples.values()) for i in range(seconds))
    if len(samples) > 1 and (overlap < seconds * 0.7 or common_bins < seconds * 0.7):
        raise AssertionError("Insufficient overlapping tenant activity to interpret the sample")
    return {"tenants": samples, "concurrent_dispatch_span_seconds": overlap if len(samples) > 1 else None,
            "seconds_with_dispatch_from_all_tenants": common_bins,
            "combined_process_measurement_seconds": round(measured, 3),
            "shared_core_cpu_seconds": round(after["cpu_seconds"] - before["cpu_seconds"], 3),
            "shared_core_end_rss_bytes": after["rss_bytes"]}


def quota_probe(target, key):
    host, port = local_address(target.base)
    with closing(http.client.HTTPConnection(host, port, timeout=10)) as conn:
        conn.request("GET", target.data("items", target.seed_id), headers={"Authorization": "Bearer " + key})
        response = conn.getresponse()
        code = json.loads(response.read())["error"]["code"]
        retry = response.getheader("Retry-After")
        if (response.status, code, retry) != (429, "rate_limited", "60"):
            raise AssertionError("Expected a structured project quota rejection and retry delay")
        return {"status": response.status, "code": code, "retry_after_seconds": int(retry)}


def check_isolation(projects, targets, writers):
    for name, other in (("steady", "pressure"), ("pressure", "steady")):
        writers[name].call("GET", projects[other].data("items", targets[other].seed_id), expect=(403,))
        writers[name].call("GET", projects[name].data("items", targets[other].seed_id), expect=(404,))
    return {"cross_project_credentials": [403, 403], "foreign_seed_in_own_namespace": [404, 404]}


def readback(project, target, expected):
    class CheckedReader(Api):
        def call(self, *args, **kwargs):
            page = super().call(*args, **kwargs)
            for item in page["items"]:
                row = item["data"]
                if row["id"] not in expected or expected[row["id"]] != row["label"]:
                    raise AssertionError("Stored ID and label differ from acknowledged write")
            return page

    with closing(CheckedReader(target.base, target.token)) as client:
        result = verify_rows(project, client, target.seed_id, len(expected))
    result["acknowledged_id_label_pairs_verified"] = len(expected) - 1
    return result


def run(core, seconds, workers):
    started = datetime.now(timezone.utc).isoformat()
    with private_database_core(core) as fixture, ExitStack() as cleanup:
        root = cleanup.enter_context(closing(Api(fixture.base, fixture.admin)))
        projects, writers, targets, rows, initial = {}, {}, {}, {}, {}
        for name in ("steady", "pressure"):
            project = Project(fixture.base, fixture.admin, "load-" + name)
            projects[name] = project
            for client in (project.editor, project.deploy):
                cleanup.callback(client.close)
            project.provision(SPEC)
            project.editor.call("POST", project.path + "/freeze", {})
            if project.editor.call("GET", project.path + "/schema")["mode"] != "production":
                raise AssertionError("Expected production mode for both tenants")
            writer = cleanup.enter_context(closing(project.issue("writer")))
            writers[name] = writer
            seed = writer.call("POST", project.data("items"), {"label": "seed"})["id"]
            targets[name] = Target(fixture.base, project.path, seed, writer.token)
            rows[name] = {seed: "seed"}
            initial[name] = project.editor.call("GET", project.path + "/metrics")
            project.editor.close()
        if targets["steady"].seed_id == targets["pressure"].seed_id:
            raise AssertionError("Expected independent seed IDs")
        report = {
            "started_utc": started, "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
            "host_limits": load.host_limits(), "seconds_per_stage": seconds, "workers_per_tenant": workers,
            "project_mode": "production", "schedulers": "independent spawned processes",
            "mix_percent": {"read_by_id": 70, "list_ten": 20, "insert": 10},
            "projects": {n: p.path.rsplit("/", 1)[1] for n, p in projects.items()},
            "initial_isolation": check_isolation(projects, targets, writers), "stages": [],
        }
        for client in writers.values():
            client.close()
        pressure = projects["pressure"]
        schedule = [("baseline", {"steady": 100}), ("pressure_500", {"steady": 100, "pressure": 500}),
                    ("pressure_1400", {"steady": 100, "pressure": 1400}),
                    ("limited_pressure_1400", {"steady": 100, "pressure": 1400})]
        for label, rates in schedule:
            limited = label == "limited_pressure_1400"
            if limited:
                root.call("PATCH", pressure.path, {"rate_limit_per_minute": QUOTA})
                root.close()
                # Begin the measured window with the full quota and no in-flight requests.
                print("Waiting 61 seconds for a fresh pressure-tenant budget", file=sys.stderr, flush=True)
                time.sleep(61)
                report["quota_cooldown_seconds"] = 61
                report["pressure_quota_per_minute"] = QUOTA
            print(f"Starting {label}", file=sys.stderr, flush=True)
            sample = measure(targets, rates, seconds, workers, fixture, rows, limited)
            report["stages"].append({"name": label, **sample})
        report["denial_probes"] = {
            "writer": quota_probe(targets["pressure"], writers["pressure"].token),
            "editor": quota_probe(targets["pressure"], pressure.editor.token),
        }
        root.call("PATCH", pressure.path, {"rate_limit_per_minute": initial["pressure"]["rate_limit_per_minute"]})
        report["quota_accounting"] = {}
        report["readback"] = {}
        for name, project in projects.items():
            metrics = project.editor.call("GET", project.path + "/metrics")
            observed = metrics["rate_limited_since_start"] - initial[name]["rate_limited_since_start"]
            load_denials = sum(s["tenants"][name]["http_429_count"] for s in report["stages"] if name in s["tenants"])
            probes = len(report["denial_probes"]) if name == "pressure" else 0
            if observed != load_denials + probes or metrics["rate_limit_per_minute"] != initial[name]["rate_limit_per_minute"]:
                raise AssertionError(f"Unexpected {name} project quota accounting")
            report["quota_accounting"][name] = {"metric_before": initial[name]["rate_limited_since_start"],
                "metric_after": metrics["rate_limited_since_start"], "server_delta": observed,
                "client_stage_429": load_denials, "client_probe_429": probes}
            report["readback"][name] = readback(project, targets[name], rows[name])
        if set(rows["steady"]).intersection(rows["pressure"]):
            raise AssertionError("Expected distinct record IDs across tenants")
        report["final_isolation"] = check_isolation(projects, targets, writers)
        with closing(Api(fixture.base)) as public:
            report["final_readiness"] = public.call("GET", "/healthz")
        if report["final_readiness"] != {"status": "ok"}:
            raise AssertionError("Core failed final readiness check")
        return fixture.serialize_report(report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--seconds", type=int, default=15)
    parser.add_argument("--workers", type=int, default=32)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 30 or not 1 <= args.workers <= 128:
        parser.error("Use 1–30 seconds and 1–128 workers per tenant")
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args.core, args.seconds, args.workers)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
