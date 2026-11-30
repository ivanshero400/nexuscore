#!/usr/bin/env python3
"""Verify authenticated HTTPS and certificate renewal on a disposable loopback HAProxy."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import hashlib
import http.client
import json
from pathlib import Path
import signal
import ssl
import subprocess
import sys
import threading
import time

from haproxy_fixture import tls_ingress
from local_client import Project
from run_database_recovery import executable, interrupt, private_database_core


ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def preflight(bundle, ca, *, host=HOST, minimum=0, error=None, fingerprint=None):
    proc = subprocess.run(
        [sys.executable, str(ROOT / "ops" / "check_tls_bundle.py"), "--bundle", str(bundle),
         "--ca", str(ca), "--host", host, "--min-valid-seconds", str(minimum)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, stdin=subprocess.DEVNULL,
    )
    if error:
        check(proc.returncode != 0 and not proc.stdout.strip(), "Invalid preflight candidate was accepted")
        check(json.loads(proc.stderr) == {"error":error}, "Preflight returned an unexpected rejection")
        return error
    check(proc.returncode == 0 and not proc.stderr.strip(), "Valid certificate failed operator preflight")
    metadata = json.loads(proc.stdout)
    check(set(metadata) == {"sha256","host","not_after","tls_version"} and metadata["host"] == host
          and metadata["sha256"] == fingerprint, "Preflight metadata differs from the candidate")
    return metadata["sha256"]


def connection(ingress, trust):
    return http.client.HTTPSConnection(HOST, ingress.port, timeout=3, context=trust)


def peer(sock):
    return hashlib.sha256(sock.getpeercert(binary_form=True)).hexdigest()


def exchange(conn, method, path, token, *, body=None, receipt=None, expected=200):
    headers = {"Authorization":"Bearer " + token}
    if receipt:
        headers["Idempotency-Key"] = receipt
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    conn.request(method, path, body=data, headers=headers)
    response = conn.getresponse()
    raw = response.read()
    check(response.status == expected, f"Authenticated {method} returned HTTP {response.status}, expected {expected}")
    return json.loads(raw)


def request(ingress, trust, expected_leaf, method, path, token, **kwargs):
    with closing(connection(ingress, trust)) as conn:
        conn.connect()
        leaf = peer(conn.sock)
        check(leaf in expected_leaf, "TLS listener presented an unexpected leaf")
        return exchange(conn, method, path, token, **kwargs), leaf


def check_untrusted(ingress):
    # connect() performs only the TCP/TLS handshake; no HTTP request or credentials were supplied.
    empty_roots = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with closing(connection(ingress, empty_roots)) as conn:
        try:
            conn.connect()
        except ssl.SSLCertVerificationError:
            return
        raise AssertionError("Untrusted client completed the TLS handshake")


def provision(fixture, stack, label):
    project = Project(fixture.base, fixture.admin, "certificate-" + label)
    stack.callback(project.editor.close)
    stack.callback(project.deploy.close)
    project.provision({"resources":[{"name":"tickets","fields":[{"name":"label","type":"text","required":True}]}]})
    writer = project.issue("writer")
    reader = project.issue("reader")
    stack.callback(writer.close)
    stack.callback(reader.close)
    project.editor.call("POST", project.path + "/freeze", {})
    return {"project":project, "write":writer.token, "read":reader.token, "payload":{"label":label}}


def verify_tenants(ingress, trust, leaf, tenants):
    for idx, tenant in enumerate(tenants):
        project = tenant["project"]
        def call(method, path, token, **kwargs):
            return request(ingress, trust, {leaf}, method, path, token, **kwargs)[0]
        schema = call("GET", project.path + "/schema", tenant["read"])
        check(schema["mode"] == "production", "Tenant was not frozen")
        record = call("POST", project.data("tickets"), tenant["write"],
                      body=tenant["payload"], receipt="shared-receipt")
        if "record" not in tenant:
            check(record["label"] == tenant["payload"]["label"], "Initial write returned a different payload")
            tenant["record"] = record
        check(record == tenant["record"], "A replay returned a different idempotent receipt")
        rows = call("GET", project.data("tickets"), tenant["read"])
        check(rows == [tenant["record"]], "Tenant records changed or duplicated")
        neighbor = tenants[1 - idx]["read"]
        call("GET", project.data("tickets", record["id"]), neighbor, expected=403)
    check(tenants[0]["record"]["id"] != tenants[1]["record"]["id"], "Tenant receipt isolation failed")


class Readers:
    """Collect start/end times and verified leafs for consecutive fresh HTTPS reads."""

    def __init__(self, ingress, trust, tenants):
        self.ingress, self.trust, self.tenants = ingress, trust, tenants
        self.samples = []
        self.lock = threading.Condition()
        self.done = threading.Event()
        self.error = None

    def run(self):
        expected = {self.ingress.rotation.initial_sha256, self.ingress.rotation.renewed_sha256}
        try:
            i = 0
            while not self.done.is_set():
                slot = i % len(self.tenants)
                tenant = self.tenants[slot]
                start = time.monotonic()
                result, leaf = request(self.ingress, self.trust, expected, "GET",
                                       tenant["project"].data("tickets", tenant["record"]["id"]), tenant["read"])
                check(result == tenant["record"], "Concurrent reader observed incorrect data")
                with self.lock:
                    self.samples.append((start, time.monotonic(), leaf, slot))
                    self.lock.notify_all()
                i += 1
                self.done.wait(.002)
        except Exception as exc:
            with self.lock:
                self.error = exc
                self.lock.notify_all()
            raise

    def wait_for_both(self, since, leaf):
        def sampled():
            return self.error is not None or len({slot for start, _, seen, slot in self.samples
                                                  if start >= since and seen == leaf}) == len(self.tenants)
        with self.lock:
            check(self.lock.wait_for(sampled, timeout=8), "Timed out waiting for fresh authenticated reads by both tenants")
            if self.error:
                raise self.error


def live_change(ingress, trust, tenant, readers, before, after, action):
    readers.wait_for_both(time.monotonic(), before)
    path = tenant["project"].data("tickets", tenant["record"]["id"])
    with closing(connection(ingress, trust)) as held:
        held.connect()
        original = held.sock
        check(peer(original) == before, "Established connection had the wrong initial leaf")
        check(exchange(held, "GET", path, tenant["read"]) == tenant["record"] and held.sock is original,
              "Could not establish a reusable authenticated connection")
        started = time.monotonic()
        result = action()
        finished = time.monotonic()
        check(held.sock is original and exchange(held, "GET", path, tenant["read"]) == tenant["record"]
              and held.sock is original, "Existing authenticated TLS connection did not survive the transaction")
    readers.wait_for_both(finished, after)
    with readers.lock:
        overlaps = sum(start <= finished and end >= started for start, end, _, _ in readers.samples)
    return result, {"action_ms":round(1000 * (finished - started), 3),
                    "fresh_read_intervals_overlapping_action":overlaps,
                    "same_authenticated_socket_before_and_after":True,
                    "tenants_verified_by_fresh_reads_after_action":2}


def run(core, haproxy):
    with private_database_core(core) as fixture, ExitStack() as stack:
        tenants = [provision(fixture, stack, label) for label in ("alpha","beta")]
        backup, _ = fixture.start_replica()
        with tls_ingress(haproxy, fixture.base, backup, certificate_rotation=True) as ingress:
            rot = ingress.rotation
            old, new = rot.initial_sha256, rot.renewed_sha256
            check(old != new, "Fixture must issue two distinct leaf certificates")
            ca_sha = hashlib.sha256(ssl.PEM_cert_to_DER_cert(ingress.ca_file.read_text())).hexdigest()
            trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            trust.minimum_version = ssl.TLSVersion.TLSv1_2
            trust.hostname_checks_common_name = False
            trust.load_verify_locations(cafile=str(ingress.ca_file))
            checks = {
                "active_sha256":preflight(rot.active_bundle, ingress.ca_file, fingerprint=old),
                "renewal_sha256":preflight(rot.renewed_bundle, ingress.ca_file, fingerprint=new),
                "mismatched_key":preflight(rot.mismatched_bundle, ingress.ca_file, error="invalid_bundle"),
                "wrong_hostname":preflight(rot.renewed_bundle, ingress.ca_file, host="localhost",
                                           error="certificate_verification_failed"),
                "minimum_30_days":preflight(rot.renewed_bundle, ingress.ca_file, minimum=2592000,
                                            error="insufficient_validity"),
            }
            check_untrusted(ingress)
            verify_tenants(ingress, trust, old, tenants)
            initial_pid = rot.pid
            readers = Readers(ingress, trust, tenants)
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(readers.run)
                try:
                    rejected, mismatch = live_change(ingress, trust, tenants[0], readers, old, old, rot.reject_mismatch)
                    check(rejected is True and rot.pid == initial_pid, "HAProxy did not reject the mismatched key in place")
                    verify_tenants(ingress, trust, old, tenants)
                    observed, renewal = live_change(ingress, trust, tenants[1], readers, old, new, rot.rotate)
                    check(observed == new and rot.pid == initial_pid and rot.pem_mode == 0o600,
                          "Live rotation did not preserve the proxy process and private bundle mode")
                    verify_tenants(ingress, trust, new, tenants)
                finally:
                    readers.done.set()
                    future.result(timeout=8)

            began = time.monotonic()
            restarted_pid = rot.restart()
            ready = time.monotonic()
            check(restarted_pid != initial_pid and restarted_pid == rot.pid and rot.pem_mode == 0o600,
                  "Restart did not persist the installed renewal")
            check(hashlib.sha256(ssl.PEM_cert_to_DER_cert(ingress.ca_file.read_text())).hexdigest() == ca_sha,
                  "The trusted root changed during the rotation")
            check_untrusted(ingress)
            verify_tenants(ingress, trust, new, tenants)
            completed = time.monotonic()
            counts = Counter(leaf for _, _, leaf, _ in readers.samples)
            return fixture.serialize_report({
                "utc":datetime.now(timezone.utc).isoformat(), "proxy":ingress.version,
                "hostname":"127.0.0.1", "san_required":True, "ca_sha256":ca_sha,
                "preflight":checks, "fresh_peer_leaf_sha256":{"before":old, "after_mismatch":old,
                                                             "after_commit":new, "after_restart":new},
                "mismatch":mismatch, "live_renewal":renewal, "live_proxy_pid_unchanged":True,
                "persisted_bundle_mode":"0600", "proxy_pid_changed_after_restart":True,
                "restart_to_proxy_ready_ms":round(1000 * (ready - began), 3),
                "restart_to_two_tenants_verified_ms":round(1000 * (completed - began), 3),
                "empty_trust_store_handshake_rejections_before_http":2,
                "continuous_reader":{"fresh_verified_requests":len(readers.samples), "errors":0,
                                     "observed_old_leaf":counts[old], "observed_renewed_leaf":counts[new],
                                     "pause_between_requests_ms":2, "includes_restart":False},
                "frozen_tenants":2, "confirmed_unique_rows_per_tenant":[1,1],
                "tenant_write_and_cross_project_checks_at":["initial","rejected_candidate","committed_renewal","restarted_proxy"],
            })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--haproxy", type=executable, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = run(args.core, args.haproxy)
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
