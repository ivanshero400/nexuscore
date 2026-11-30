#!/usr/bin/env python3
"""Exercise HTTPS and automatic backend selection on a disposable HAProxy listener."""
import argparse
from collections import Counter
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
import signal
import ssl
import time

from haproxy_fixture import tls_ingress
from local_client import Project
from run_database_recovery import executable, interrupt, private_database_core


def check(condition, message):
    if not condition:
        raise AssertionError(message)


class Client:
    def __init__(self, port, ca_file, token):
        self.port = port
        self.context = ssl.create_default_context(cafile=ca_file)
        self.token = token
        self.tls_versions = set()

    def request(self, method, path, body=None, key=None):
        headers = {"Authorization": "Bearer " + self.token}
        if key:
            headers["Idempotency-Key"] = key
        payload = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body).encode()
        # Each probe represents a new connection to the same client-facing TLS origin.
        with closing(http.client.HTTPSConnection("127.0.0.1", self.port, context=self.context, timeout=3)) as conn:
            conn.connect()
            self.tls_versions.add(conn.sock.version())
            conn.request(method, path, payload, headers)
            response = conn.getresponse()
            raw = response.read()
            value = json.loads(raw) if response.getheader("Content-Type", "").startswith("application/json") else None
            return response.status, response.getheader("X-Nexus-Test-Backend"), value


def wait_for_read(ingress, client, path, record, since, state_name, state_wanted):
    deadline = since + 20
    state_ms, read_ms = None, None
    attempts = Counter()
    while time.monotonic() < deadline:
        if ingress.backend_state(state_name) == state_wanted and state_ms is None:
            state_ms = 1000 * (time.monotonic() - since)
        status, backend, body = client.request("GET", path)
        attempts[str(status)] += 1
        if status == 200:
            check(backend == "backup" and body == record, "Expected the original record from the backup")
            if read_ms is None:
                read_ms = 1000 * (time.monotonic() - since)
        else:
            check(status in (502, 503, 504), f"Unexpected transition response {status}")
        if state_ms is not None and read_ms is not None:
            return {"observed_state_ms": round(state_ms, 3), "first_verified_read_ms": round(read_ms, 3),
                    "http_probes": dict(attempts)}
        time.sleep(.02)
    raise AssertionError("Stable ingress routing did not recover within 20 seconds")


def run(core, haproxy):
    with private_database_core(core) as fixture, ExitStack() as stack:
        p = Project(fixture.base, fixture.admin, "tls-ingress")
        stack.callback(p.editor.close)
        stack.callback(p.deploy.close)
        p.provision({"resources": [{"name": "tickets", "fields": [{"name": "label", "type": "text"}]}]})
        writer = p.issue("writer")
        stack.callback(writer.close)
        p.editor.call("POST", p.path + "/freeze", {})
        backup, peer = fixture.start_replica()
        with tls_ingress(haproxy, fixture.base, backup) as ingress:
            # A context with no trust roots must fail before it sends any credential.
            with closing(http.client.HTTPSConnection("127.0.0.1", ingress.port, timeout=3,
                         context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))) as untrusted:
                try:
                    untrusted.connect()
                except ssl.SSLCertVerificationError:
                    pass
                else:
                    raise AssertionError("Connection accepted with an empty trust store")

            client = Client(ingress.port, ingress.ca_file, writer.token)
            data = p.data("tickets")
            body = {"label": "accepted-before-failure"}
            status, source, original = client.request("POST", data, body, "first-ticket")
            check(status == 200 and source == "primary", "Original write did not reach primary")
            record_path = p.data("tickets", original["id"])

            cut = time.monotonic()
            fixture.process.kill()
            check(fixture.process.wait(timeout=5) == -signal.SIGKILL, "Primary API did not exit")
            api_loss = wait_for_read(ingress, client, record_path, original, cut, "primary", "DOWN")
            status, source, replay = client.request("POST", data, body, "first-ticket")
            check((status, source, replay) == (200, "backup", original), "Failover lost the original receipt")

            # The surviving API process remains alive as its database disappears.
            db_cut = time.monotonic()
            fixture.crash()
            while time.monotonic() < db_cut + 20 and ingress.backend_state("backup") != "DOWN":
                time.sleep(.02)
            check(ingress.backend_state("backup") == "DOWN" and peer.poll() is None,
                  "HTTP readiness failed to remove an alive API with a stopped database")
            down_ms = round(1000 * (time.monotonic() - db_cut), 3)
            status, _, unavailable = client.request("GET", record_path)
            check(status == 503 and unavailable is None, "Expected a proxy-generated unavailable response")

            restart = time.monotonic()
            fixture.start_database()
            db_return = wait_for_read(ingress, client, record_path, original, restart, "backup", "UP")
            status, source, fresh = client.request("POST", data, {"label": "after-recovery"}, "second-ticket")
            check(status == 200 and source == "backup" and fresh["id"] != original["id"], "New write failed")
            status, source, rows = client.request("GET", p.data("tickets", limit=10))
            check(status == 200 and source == "backup" and len(rows) == 2 and original in rows and fresh in rows,
                  "Final authenticated readback does not match the writes")
            return fixture.serialize_report({
                "utc": datetime.now(timezone.utc).isoformat(), "proxy": ingress.version,
                "topology": "One loopback TLS origin, two API processes, one disposable PostgreSQL",
                "health_check": {"path": "/healthz", "expected_http": 200, "interval_ms": ingress.check_interval_ms,
                                 "fall": ingress.fall, "rise": ingress.rise},
                "negotiated_tls_versions": sorted(client.tls_versions),
                "client_probe_pause_ms": 20, "client_ca_and_ip_verified": True, "untrusted_certificate_rejected": True,
                "primary_api_loss": api_loss, "idempotent_replay_matched": True,
                "database_loss_to_last_backend_observed_down_ms": down_ms,
                "all_backends_down_http": 503, "database_restart": db_return, "final_unique_rows": len(rows),
            })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--haproxy", type=executable, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args.core, args.haproxy)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
