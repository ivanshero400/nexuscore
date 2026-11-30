#!/usr/bin/env python3
"""Measure authenticated reads and writes against a disposable local NexusCore project."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import http.client
import json
import math
import os
from pathlib import Path
import platform
import re
import signal
import subprocess
from queue import Empty, Full, Queue
import sys
import threading
import time
from uuid import uuid4

from local_client import Api, Project, admin_key


def percentiles(values):
    if not values:
        return None
    ordered = sorted(values)
    return {
        f"p{p}": round(ordered[math.ceil(len(ordered) * p / 100) - 1] * 1000, 3)
        for p in (50, 95, 99)
    }


def proc_usage(pid):
    if pid is None:
        return None
    stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    page_count = int(Path(f"/proc/{pid}/statm").read_text().split()[1])
    return {
        "cpu_seconds": (int(stat[11]) + int(stat[12])) / os.sysconf("SC_CLK_TCK"),
        "rss_bytes": page_count * os.sysconf("SC_PAGE_SIZE"),
    }


class ConnectionSampler:
    """Count connections to the benchmark project using a local PostgreSQL container."""

    def __init__(self, container, project_id):
        self.container = container
        if not re.fullmatch("[a-f0-9]{24}", project_id):
            raise ValueError("Unexpected project ID")
        self.query = "SELECT numbackends FROM pg_stat_database WHERE datname = 'nx_" + project_id + "'"
        self.samples = []
        self.error = None
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run)

    def sample(self):
        """Read a single connection count without starting the sampler thread."""
        output = subprocess.check_output(
            ["docker", "exec", self.container, "psql", "-XqAt", "-U", "postgres", "-d", "postgres", "-c", self.query],
            timeout=4, stderr=subprocess.DEVNULL, text=True,
        )
        return int(output.strip())

    def _run(self):
        try:
            while not self.stop.is_set():
                self.samples.append(self.sample())
                self.stop.wait(1)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            self.error = type(error).__name__


def stage(project, token, seed_id, rate, seconds, workers, server_pid, pg_container, *, client_factory=Api):
    pending = Queue(maxsize=workers * 2)
    results = []
    lock = threading.Lock()
    run_id = str(uuid4())
    ready = threading.Barrier(workers + 1)
    cancelled = threading.Event()
    list_url = project.data("items", limit=10, sort="id")
    get_url = project.data("items", seed_id)
    post_url = project.data("items")

    def worker():
        try:
            ready.wait()
        except threading.BrokenBarrierError:
            return
        api = client_factory(project.base, token)
        samples = []
        try:
            while not cancelled.is_set():
                try:
                    job = pending.get(timeout=0.25)
                except Empty:
                    continue
                if job is None:
                    pending.task_done()
                    break
                index, due = job
                start = time.monotonic()
                is_insert = index % 10 == 0
                try:
                    if is_insert:
                        status, _ = api.raw("POST", post_url, {"label": f"{run_id}-{index}"})
                    elif index % 10 in (1, 2):
                        status, _ = api.raw("GET", list_url)
                    else:
                        status, _ = api.raw("GET", get_url)
                except (OSError, http.client.HTTPException):
                    status = "transport_error"
                end = time.monotonic()
                samples.append((status, start - due, end - start, end - due, is_insert))
                pending.task_done()
        finally:
            api.close()
            with lock:
                results.extend(samples)

    clients = [threading.Thread(target=worker) for _ in range(workers)]
    monitor = ConnectionSampler(pg_container, project.path.rsplit("/", 1)[1]) if pg_container else None
    try:
        for client in clients:
            client.start()
        if monitor:
            monitor.thread.start()
        ready.wait()
        sent = 0
        dropped = 0
        cpu0 = time.process_time()
        before = proc_usage(server_pid)
        rss_samples = [before["rss_bytes"]] if before else []
        start = time.monotonic()
        sample_at = start + 1
        total = int(rate * seconds)
        for i in range(total):
            due = start + i / rate
            wait = due - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            # Drop stale arrivals if the generator itself was descheduled.
            now = time.monotonic()
            if now >= sample_at and server_pid is not None:
                rss_samples.append(proc_usage(server_pid)["rss_bytes"])
                sample_at = now + 1
            if now - due > 0.1:
                dropped += 1
                continue
            try:
                pending.put_nowait((i, due))
                sent += 1
            except Full:
                dropped += 1
        remaining = len(clients)
        while remaining and any(client.is_alive() for client in clients):
            try:
                pending.put(None, timeout=0.25)
                remaining -= 1
            except Full:
                continue
        for client in clients:
            client.join()
        elapsed = time.monotonic() - start
        after = proc_usage(server_pid)
    finally:
        cancelled.set()
        ready.abort()
        if monitor:
            monitor.stop.set()
        for client in clients:
            if client.ident is not None:
                client.join()
        if monitor and monitor.thread.ident is not None:
            monitor.thread.join()
    if len(results) != sent:
        raise RuntimeError(f"Load workers completed {len(results)} of {sent} dispatched requests")
    statuses = Counter(str(s[0]) for s in results)
    successes = [s for s in results if isinstance(s[0], int) and 200 <= s[0] < 300]
    rejected = statuses.get("429", 0)
    if before and after:
        rss_samples.append(after["rss_bytes"])
    return {
        "target_rps": rate,
        "offered": total,
        "dispatched": sent,
        "generator_dropped": dropped,
        "seconds_including_drain": round(elapsed, 3),
        "completed_rps": round(len(results) / elapsed, 2),
        "successful_rps": round(len(successes) / elapsed, 2),
        "successful_insert_count": sum(s[4] for s in successes),
        "status_counts": dict(statuses),
        "http_429_count": rejected,
        "error_percent_of_dispatched": round(100 * (len(results) - len(successes)) / len(results), 3) if results else None,
        "successful_latency_ms_including_queue": percentiles([s[3] for s in successes]),
        "successful_service_ms": percentiles([s[2] for s in successes]),
        "generator_queue_ms": percentiles([s[1] for s in results]),
        "client_cpu_cores": round((time.process_time() - cpu0) / elapsed, 3),
        "server_cpu_cores": round((after["cpu_seconds"] - before["cpu_seconds"]) / elapsed, 3) if before else None,
        "project_db_peak_sampled_connections": max(monitor.samples) if monitor and monitor.samples else None,
        "project_db_connection_samples": len(monitor.samples) if monitor else None,
        "project_db_sampling_error": monitor.error if monitor else None,
        "server_start_rss_bytes": before["rss_bytes"] if before else None,
        "server_end_rss_bytes": after["rss_bytes"] if after else None,
        "server_peak_sampled_rss_bytes": max(rss_samples) if rss_samples else None,
    }


def host_limits():
    def read(path):
        try:
            return Path(path).read_text().strip()
        except OSError:
            return None

    cpuinfo = read("/proc/cpuinfo") or ""
    model = next((line.split(":", 1)[1].strip() for line in cpuinfo.splitlines() if line.startswith("model name")), None)
    return {
        "cpu_model": model,
        "available_cpu_ids": sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None,
        "cgroup_cpu_max": read("/sys/fs/cgroup/cpu.max"),
        "cgroup_memory_max_bytes": read("/sys/fs/cgroup/memory.max"),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    parser.add_argument("--rates", nargs="+", type=int, default=[100, 500, 1000, 2000])
    parser.add_argument("--seconds", type=int, default=10)
    parser.add_argument("--workers", type=int, default=32)
    server = parser.add_mutually_exclusive_group()
    server.add_argument("--server-pid", type=int, help="Local Linux service PID for CPU and sampled RSS")
    server.add_argument("--server-container", help="Local Linux Docker container; record its image, PID and resource usage")
    parser.add_argument("--freeze", action="store_true", help="Freeze the benchmark project before measuring its data-plane requests")
    parser.add_argument("--postgres-container", help="Local PostgreSQL container supporting psql as postgres for sampled project connection counts")
    args = parser.parse_args()
    if args.postgres_container and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.postgres_container):
        parser.error("Specify a Docker container name or ID")
    if not (1 <= args.workers <= 256 and 1 <= args.seconds <= 120 and
            all(1 <= x <= 10000 for x in args.rates) and sum(args.rates) * args.seconds <= 1000000):
        parser.error("Use 1–256 workers, 1–120 seconds, 1–10000 rps and at most one million arrivals")
    image_id = None
    if args.server_container:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.server_container):
            parser.error("Specify a Docker container name or ID")
        line = subprocess.check_output(
            ["docker", "inspect", "--format", "{{.State.Pid}} {{.Image}}", args.server_container], text=True, timeout=5,
        )
        pid, image_id = line.strip().split()
        args.server_pid = int(pid)
    if args.server_pid is not None:
        proc_usage(args.server_pid)
    root = admin_key()
    started_at = datetime.now(timezone.utc).isoformat()
    t0 = time.monotonic()
    project = Project(args.base, root, "load")
    t1 = time.monotonic()
    project.provision({"resources":[{"name":"items","fields":[{"name":"label","type":"text","required":True}]}]})
    t2 = time.monotonic()
    if args.freeze:
        project.editor.call("POST", project.path + "/freeze", {})
    mode = project.editor.call("GET", project.path + "/schema")["mode"]
    if args.freeze and mode != "production":
        raise AssertionError("Benchmark project must be frozen")
    client = project.issue("writer")
    try:
        seed = client.call("POST", project.data("items"), {"label":"seed"})
        client.call("GET", project.data("items", seed["id"]))
        report = {
            "utc_start": started_at,
            "service_origin": args.base,
            "project_id": project.path.rsplit("/", 1)[1],
            "client_platform": platform.platform(),
            "load_host": host_limits(),
            "server_image_id": image_id,
            "project_mode": mode,
            "python": sys.version.split()[0],
            "workers": args.workers,
            "seconds_per_stage": args.seconds,
            "mix": {"get_by_id_percent":70, "list_ten_percent":20, "insert_percent":10},
            "project_creation_ms": round((t1 - t0) * 1000, 3),
            "schema_plan_apply_and_verify_ms": round((t2 - t1) * 1000, 3),
            "stages": [],
        }
        for rate in args.rates:
            result = stage(project, client.token, seed["id"], rate, args.seconds, args.workers, args.server_pid, args.postgres_container)
            report["stages"].append(result)
            print(f"Completed {rate} offered rps: {result['successful_rps']} successful rps", file=sys.stderr)
        print(json.dumps(report, indent=2))
    finally:
        client.close()
        project.deploy.close()
        project.editor.close()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
