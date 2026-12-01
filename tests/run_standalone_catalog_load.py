#!/usr/bin/env python3
"""Measure scoped catalog reads on a private Waitress process serving the verified bookstore fixture."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import secrets
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from uuid import UUID

from load import host_limits, percentiles, proc_usage
from local_client import Api
from releases import verify
from restart import stop
from run_standalone_catalog import PUBLIC_FIELDS, SELLER_FIELDS, private_json
from run_standalone_flask import clean_env


SCOPES = ("catalog", "seller_a", "seller_b")
BOOKS = {
    "Moon Atlas": ("seller_a", 299, True), "Night Draft": ("seller_a", 450, False),
    "North Wind": ("seller_a", 500, True), "Tide Tables": ("seller_b", 899, True),
    "Tide Draft": ("seller_b", 950, False), "East Wind": ("seller_b", 9007199254740993, True),
}
RATES = (100, 500, 1000, 2000)
CLIENTS, QUEUE_CAPACITY = 16, 32
LATE_LIMIT_SECONDS = 0.1
LAUNCH = """
from importlib.metadata import version
import json, sys
from app import app
from waitress import create_server
service = create_server(app, host="127.0.0.1", port=0, threads=4, connection_limit=100)
print(json.dumps({"port": int(service.effective_port), "version": version("waitress"),
                  "python": sys.version.split()[0], "threads": service.adj.threads,
                  "connection_limit": service.adj.connection_limit, "backlog": service.adj.backlog,
                  "channel_timeout": service.adj.channel_timeout}), flush=True)
service.run()
"""


@contextmanager
def local_service(python, directory, key_file):
    child = subprocess.Popen([python, "-B", "-c", LAUNCH], cwd=directory, env={
        **clean_env(), "NEXUS_CATALOG_KEYS_FILE": str(key_file)}, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(child.stdout, selectors.EVENT_READ)
            verify(ready.select(12), "Waitress startup timed out")
            line = child.stdout.readline()
            verify(line, "Waitress failed to start with the generated catalog and private keys")
            config = json.loads(line)
            port = config.pop("port")
            verify(type(port) is int and 0 < port < 65536, "Invalid local Waitress listener")
        yield f"http://127.0.0.1:{port}", child.pid, config
    finally:
        stop(child)
        child.stdout.close()


def reference_rows(origin, path, keys, version):
    """Independently check warm-up replies, then retain their exact bytes for the timed comparisons."""
    payloads = {}
    ids = {}
    with closing(Api(origin)) as api:
        for scope, token in keys.items():
            status, raw, reply = api.raw_with_headers("GET", path, headers={"Authorization": "Bearer " + token})
            verify(status == 200 and metadata_ok(reply, version), "Warm-up read lacks scoped response metadata")
            rows = json.loads(raw)
            expected = {title for title, (owner, _, published) in BOOKS.items()
                        if (published if scope == "catalog" else owner == scope)}
            verify(isinstance(rows, list) and len(rows) == len(expected) and {r["title"] for r in rows} == expected,
                   f"{scope} warm-up returned the wrong set of books")
            fields = set(PUBLIC_FIELDS if scope == "catalog" else SELLER_FIELDS)
            for row in rows:
                title = row["title"]
                _, price, published = BOOKS[title]
                verify(set(row) == fields and type(row["price_minor"]) is int and row["price_minor"] == price,
                       "Visible price or field set differs from the fixture")
                if scope != "catalog":
                    verify(row["published"] is published and row["seller_note"] == ("editorial " + title if published else None),
                           "Seller received wrong publication state or notes")
                verify(str(UUID(row["id"])) == row["id"] and ids.setdefault(title, row["id"]) == row["id"],
                       "Inconsistent fixture row identity across scopes")
            verify([row["id"] for row in rows] == sorted(row["id"] for row in rows), "Catalog rows are out of order")
            payloads[scope] = raw
    verify(len(set(ids.values())) == len(BOOKS), "Fixture book identities are not distinct")
    return payloads


def metadata_ok(headers, version):
    return (headers.get_content_type() == "application/json"
            and headers.get("Nexus-Definition-Version") == version
            and "no-store" in headers.get("Cache-Control", ""))


def measure(origin, path, keys, version, oracle, pid, rate, seconds, *, sample_usage=proc_usage):
    auth = {scope: {"Authorization": "Bearer " + token} for scope, token in keys.items()}

    def read(api, scope, sequence):
        status, raw, headers = api.raw_with_headers("GET", path, headers=auth[scope])
        if status != 200:
            return f"http_{status}"
        if raw != oracle[scope] or not metadata_ok(headers, version):
            return "content_or_scope_mismatch"
        return "valid"

    def warm_client(api):
        for scope in SCOPES:
            verify(read(api, scope, None) == "valid", "Client warm-up failed")

    return measure_arrivals(origin, pid, rate, seconds, SCOPES, warm_client, read, sample_usage=sample_usage)


def open_client(origin):
    return closing(Api(origin))


def measure_arrivals(origin, pid, rate, seconds, scopes, warm_client, send, *, sample_usage=proc_usage,
                     client_context=open_client):
    """Schedule bounded, evenly spaced arrivals. The caller validates each transmitted response."""
    pending = Queue(maxsize=QUEUE_CAPACITY)
    ready = threading.Barrier(CLIENTS + 1)
    done = threading.Event()

    def client():
        samples = []
        with client_context(origin) as api:
            try:
                warm_client(api)
                ready.wait(timeout=15)
                while True:
                    try:
                        due, scope, sequence = pending.get(timeout=0.05)
                    except Empty:
                        if done.is_set():
                            break
                        continue
                    sent = time.monotonic()
                    try:
                        result = send(api, scope, sequence)
                    except (OSError, http.client.HTTPException):
                        result = "transport_error"
                    end = time.monotonic()
                    samples.append((scope, result, due, sent, end))
            except BaseException:
                ready.abort()
                raise
        return samples

    dropped = Counter()
    with ThreadPoolExecutor(CLIENTS) as pool:
        threads = [pool.submit(client) for _ in range(CLIENTS)]
        try:
            ready.wait(timeout=15)
            before = sample_usage(pid)
            rss = [before["rss_bytes"]]
            start = time.monotonic()
            sample_at = start + 0.2
            for i in range(rate * seconds):
                due = start + i / rate
                pause = due - time.monotonic()
                if pause > 0:
                    time.sleep(pause)
                now = time.monotonic()
                if now >= sample_at:
                    rss.append(sample_usage(pid)["rss_bytes"])
                    sample_at = now + 0.2
                if now - due > LATE_LIMIT_SECONDS:
                    dropped["late_generator"] += 1
                    continue
                try:
                    pending.put_nowait((due, scopes[i % len(scopes)], i))
                except Full:
                    dropped["full_client_queue"] += 1
        finally:
            done.set()
        samples = [sample for thread in threads for sample in thread.result(timeout=20)]
    after = sample_usage(pid)
    rss.append(after["rss_bytes"])
    total = rate * seconds
    verify(len(samples) + sum(dropped.values()) == total, "Measured arrivals do not add up")
    valid = [row for row in samples if row[1] == "valid"]
    elapsed = max(seconds, max((row[4] - start for row in samples), default=0))
    cpu = after["cpu_seconds"] - before["cpu_seconds"]
    return {"offered_rps": rate, "offered_requests": total, "sent_requests": len(samples),
            "dropped_requests": sum(dropped.values()), "drop_reasons": dict(dropped),
            "valid_responses": len(valid), "errors": len(samples) - len(valid),
            "error_breakdown": dict(Counter(row[1] for row in samples if row[1] != "valid")),
            "valid_by_scope": dict(Counter(row[0] for row in valid)),
            "elapsed_with_drain_seconds": round(elapsed, 4), "valid_responses_per_second": round(len(valid) / elapsed, 2),
            "valid_latency_ms_from_scheduled": percentiles([end-due for _, _, due, _, end in valid]),
            "valid_latency_ms_from_send": percentiles([end-sent for _, _, _, sent, end in valid]),
            "server_cpu_seconds": round(cpu, 4), "server_cpu_percent_of_one_core": round(100 * cpu / elapsed, 2),
            "server_start_rss_bytes": rss[0], "server_peak_sampled_rss_bytes": max(rss), "server_end_rss_bytes": rss[-1]}


def run(catalog, python, sustain=False):
    rates, seconds = ((2000,), 60) if sustain else (RATES, 5)
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="nexus-catalog-load-") as tmp:
        private = Path(tmp)
        service = private / "service"
        service.mkdir(mode=0o700)
        for filename in ("app.py", "wire.py", "manifest.json", "catalog.sqlite"):
            src = catalog / filename
            verify(src.is_file() and not src.is_symlink(), f"Missing generated {filename}")
            if filename.endswith(".py"):
                verify(src.read_bytes() == (root/"sdk/standalone/catalog"/filename).read_bytes(),
                       "Supply a bookstore catalog generated from this checkout")
            shutil.copyfile(src, service / filename)
        manifest = json.loads((service/"manifest.json").read_bytes())
        verify(manifest["format"] == "nexuscore.flask-catalog.v1" and manifest["resource"] == "books"
               and manifest["scopes"] == {"catalog": PUBLIC_FIELDS, "seller_a": SELLER_FIELDS, "seller_b": SELLER_FIELDS},
               "This load fixture requires the generated public and two-seller bookstore")
        with (service/"catalog.sqlite").open("rb") as f:
            verify(hashlib.file_digest(f, "sha256").hexdigest() == manifest["catalog_sha256"], "Catalog digest mismatch")
        keys = {scope: secrets.token_urlsafe(32) for scope in SCOPES}
        keyfile = private/"keys"
        private_json(keyfile, keys)
        path = "/v1/projects/" + manifest["project_id"] + "/data/books?sort=id"
        started = datetime.now(timezone.utc).isoformat()
        with local_service(python, service, keyfile) as (origin, pid, config):
            version = str(manifest["definition_version"])
            oracle = reference_rows(origin, path, keys, version)
            stages = [measure(origin, path, keys, version, oracle, pid, rate, seconds) for rate in rates]
    return {"started_utc": started, "completed_utc": datetime.now(timezone.utc).isoformat(),
            "catalog_sha256": manifest["catalog_sha256"], "definition_version": manifest["definition_version"],
            "server": {"wsgi": "Waitress", "processes": 1, **config}, "load_host": host_limits(),
            "client_workers": CLIENTS, "queue_capacity": QUEUE_CAPACITY, "seconds_per_stage": seconds,
            "generator_lateness_drop_threshold_ms": int(LATE_LIMIT_SECONDS * 1000),
            "warmup_reads_per_client_per_stage": len(SCOPES),
            "workload": "round-robin public, seller A and seller B GET listings ordered by id",
            "stage_results": stages, "verified_all_sent_responses": all(s["errors"] == 0 for s in stages)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", required=True, type=Path, help="synthetic artifact from run_standalone_catalog.py --example-out")
    parser.add_argument("--python", required=True, type=os.path.abspath, help="private venv with Flask and Waitress")
    parser.add_argument("--sustain", action="store_true", help="offer 2,000 reads/second for one minute")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    result = run(args.catalog.resolve(), args.python, args.sustain)
    output = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    print(output, end="")
    sys.exit(0 if result["verified_all_sent_responses"] else 1)
