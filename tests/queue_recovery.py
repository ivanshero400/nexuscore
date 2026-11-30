"""Measure webhook delivery and crash recovery through a disposable loopback API."""

import argparse
import base64
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import tempfile
import threading
import time

from local_client import Project, admin_key
from restart import stop


def receiver(db_path, secret, committed, release):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            arrival = time.time()
            tick = time.monotonic()
            body = self.rfile.read(int(self.headers["Content-Length"]))
            event_id = self.headers.get("Nexus-Delivery-ID", "")
            stamp = self.headers.get("Nexus-Timestamp", "")
            digest = hmac.new(secret, f"{stamp}.{event_id}.".encode() + body, hashlib.sha256)
            if (self.path != "/hook" or self.headers.get("Authorization") is not None
                    or not stamp.isdecimal() or abs(arrival - int(stamp)) > 300
                    or not hmac.compare_digest("v1=" + digest.hexdigest(),
                                               self.headers.get("Nexus-Signature", ""))):
                self.send_error(400)
                return
            with closing(sqlite3.connect(db_path)) as db, db:
                db.execute("INSERT INTO arrivals VALUES (?, ?, ?, ?)", (event_id, body, arrival, tick))
                new = db.execute("INSERT OR IGNORE INTO effects VALUES (?)", (event_id,)).rowcount
            if new and json.loads(body) == {"item": "crash"}:
                committed.set()
                if not release.wait(10):
                    self.send_error(503)
                    return
            self.send_response(204)
            try:
                self.end_headers()
            except (ConnectionResetError, BrokenPipeError):
                pass  # The first worker is deliberately killed before this response.

        def log_message(self, *args):
            pass

    return Handler


def distribution(samples):
    samples = sorted(samples)
    result = {"count": len(samples), "min": round(samples[0], 3)}
    for name, fraction in (("p50", .50), ("p95", .95), ("p99", .99)):
        result[name] = round(samples[math.ceil(len(samples) * fraction) - 1], 3)
    result["max"] = round(samples[-1], 3)
    return result


def run(base, worker):
    with ExitStack() as stack:
        project = Project(base, admin_key(), "webhook-recovery")
        queue = project.path + "/jobs"
        key = project.issue("queue:webhook")
        for client in (key, project.editor, project.deploy):
            stack.callback(client.close)
        db_path = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "receiver.sqlite"
        db = stack.enter_context(closing(sqlite3.connect(db_path)))
        db.executescript("""
            CREATE TABLE effects (id TEXT PRIMARY KEY);
            CREATE TABLE arrivals (id TEXT, body BLOB, wall REAL, tick REAL);
        """)
        committed, release = threading.Event(), threading.Event()
        secret = secrets.token_bytes(32)
        server = stack.enter_context(HTTPServer(("127.0.0.1", 0),
                                               receiver(db_path, secret, committed, release)))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        stack.callback(thread.join)
        stack.callback(server.shutdown)
        stack.callback(release.set)

        def start_worker():
            process = subprocess.Popen([worker], env={
                "PATH": os.defpath, "NEXUS_URL": base, "NEXUS_QUEUE_KEY": key.token,
                "NEXUS_PROJECT_ID": project.path.rsplit("/", 1)[1],
                "NEXUS_WEBHOOK_URL": f"http://127.0.0.1:{server.server_port}/hook",
                "NEXUS_WEBHOOK_SECRET": base64.b64encode(secret).decode(),
                "NEXUS_WEBHOOK_LOCAL_TEST": "true",
            })
            stack.callback(stop, process)
            return process

        def enqueue(item, delay=0):
            return project.editor.call("POST", queue, {
                "channel": "webhook", "payload": {"item": item}, "delay_seconds": delay,
            }, headers={"Idempotency-Key": item})

        def status(job_id):
            return project.editor.call("GET", f"{queue}/{job_id}")

        crash = enqueue("crash")["id"]
        before_claim = time.monotonic()
        first = start_worker()
        if not committed.wait(8):
            raise AssertionError("First worker did not reach the committed receiver effect")
        first.kill()
        first.wait(timeout=5)
        release.set()
        observed = status(crash)
        if (observed["status"], observed["attempts"]) != ("running", 1):
            raise AssertionError("The interrupted job should still hold its first lease")

        cohort = {}
        for group, count, delay in (("immediate", 64, 0), ("delayed", 32, 2)):
            for number in range(count):
                item = f"{group}-{number}"
                job = enqueue(item, delay)
                available = datetime.fromisoformat(job["available_at"].replace("Z", "+00:00"))
                cohort[job["id"]] = (group, item, available.timestamp())
        replacement = start_worker()
        while time.monotonic() < before_claim + 95:
            if replacement.poll() is not None:
                raise AssertionError("Replacement worker exited")
            if status(crash)["status"] == "done":
                break
            time.sleep(.5)
        else:
            raise AssertionError("Lease was not reclaimed and acknowledged within 95 seconds")
        if status(crash)["attempts"] != 2:
            raise AssertionError("Expected exactly two attempts on the interrupted job")
        retries = db.execute("SELECT tick, body FROM arrivals WHERE id=? ORDER BY tick", (crash,)).fetchall()
        if (len(retries) != 2 or retries[1][0] < before_claim + 60
                or any(json.loads(body) != {"item": "crash"} for _, body in retries)):
            raise AssertionError("Unexpected recovery timing, payload or number of deliveries")

        lag = {"immediate": [], "delayed": []}
        for event_id, (group, item, available) in cohort.items():
            observed = status(event_id)
            arrivals = db.execute("SELECT body,wall,tick FROM arrivals WHERE id=?", (event_id,)).fetchall()
            if len(arrivals) != 1 or (observed["status"], observed["attempts"]) != ("done", 1):
                raise AssertionError("A cohort job did not complete once")
            body, arrival, tick = arrivals[0]
            if json.loads(body) != {"item": item} or tick >= retries[1][0] or arrival < available:
                raise AssertionError("Unexpected payload, blocked or premature cohort delivery")
            lag[group].append(1000 * (arrival - available))
        effects = db.execute("SELECT count(*) FROM effects").fetchone()[0]
        deliveries = db.execute("SELECT count(*) FROM arrivals").fetchone()[0]
        if effects != len(cohort) + 1 or deliveries != effects + 1:
            raise AssertionError("Receiver ledger does not match the submitted jobs")
        return {
            "measured_at_utc": datetime.now(timezone.utc).isoformat(),
            "workload": "One replacement webhook worker, 64 queued jobs and 32 jobs delayed by 2 s on loopback",
            "metric": "PostgreSQL available_at to receiver HTTP handler entry, nearest-rank milliseconds",
            "dispatch_ms": {group: distribution(values) for group, values in lag.items()},
            "signed_deliveries": deliveries, "unique_receiver_effects": effects,
            "interrupted_job": {"delivery_attempts": len(retries), "committed_receiver_effects": 1,
                                "redelivery_seconds": round(retries[1][0] - retries[0][0], 3)},
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="Disposable loopback NexusCore origin")
    parser.add_argument("--worker", required=True, help="Path to the nexus-webhook executable")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = json.dumps(run(args.base, args.worker), indent=2) + "\n"
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
