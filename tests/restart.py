#!/usr/bin/env python3
"""Crash a private test API process during a blocked transaction, restart it, verify recovery."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import http.client
import ipaddress
import os
import re
import selectors
import socket
import subprocess
import time
from urllib.parse import urlsplit
from uuid import UUID

from local_client import Api, Project, admin_key


def wait_ready(process, base):
    for _ in range(80):
        if process.poll() is not None:
            raise AssertionError("Private test server exited before readiness")
        api = Api(base)
        try:
            if api.call("GET", "/healthz")["status"] == "ok":
                return
        except (OSError, http.client.HTTPException):
            pass
        finally:
            api.close()
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for private test service")


def start(binary, port):
    process = subprocess.Popen(
        [binary], env={**os.environ, "NEXUS_LISTEN": f"127.0.0.1:{port}"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        wait_ready(process, f"http://127.0.0.1:{port}")
    except BaseException:
        stop(process)
        raise
    return process


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def run(binary, container):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", container):
        raise ValueError("Use a local container name")
    db = urlsplit(os.environ.get("NEXUS_DATABASE_URL", ""))
    if db.hostname != "localhost" and (not db.hostname or not ipaddress.ip_address(db.hostname).is_loopback):
        raise ValueError("Use a local disposable PostgreSQL URL")
    token = admin_key()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    process = start(binary, port)
    try:
        p = Project(base, token, "crash-test")
        p.provision({"resources":[{"name":"items","fields":[{"name":"value","type":"text","required":True}]}]})
        client = p.issue("writer")
        ids = [str(UUID(client.call("POST", p.data("items"), {"value":"old"})["id"])) for _ in range(2)]
        project_id = p.path.rsplit("/", 1)[1]
        if not re.fullmatch(r"[0-9a-f]{24}", project_id):
            raise AssertionError("Unexpected project identifier")
        dbname = "nx_" + project_id
        psql = ["docker","exec","-i",container,"psql","-XqAt","-v","ON_ERROR_STOP=1","-U","postgres","-d",dbname]
        command = {"operations":[{"method":"PATCH","resource":"items","id":i,"body":{"value":"new"}} for i in ids]}
        with subprocess.Popen(psql, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1) as blocker:
            try:
                # Hold the second update behind a row lock. The first update is uncommitted.
                blocker.stdin.write(f"BEGIN; SELECT 1 FROM app.r_items WHERE id='{ids[1]}' FOR UPDATE;\n")
                blocker.stdin.flush()
                with selectors.DefaultSelector() as sel:
                    sel.register(blocker.stdout, selectors.EVENT_READ)
                    if not sel.select(timeout=4) or blocker.stdout.readline().strip() != "1":
                        raise AssertionError("Could not acquire the test row lock")
                with ThreadPoolExecutor(max_workers=1) as thread:
                    response = thread.submit(client.raw, "POST", p.path + "/batch", command)
                    q = "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND usename = 'nr_" + project_id + "' AND wait_event_type = 'Lock'"
                    for _ in range(20):
                        count = subprocess.check_output(psql + ["-c", q], text=True, timeout=2)
                        if int(count.strip()) > 0:
                            break
                        time.sleep(0.05)
                    else:
                        raise AssertionError("Runtime session did not reach the expected row lock")
                    process.kill()
                    process.wait(timeout=3)
                    try:
                        response.result(timeout=4)
                    except (OSError, http.client.HTTPException):
                        pass
                    else:
                        raise AssertionError("Interrupted operation unexpectedly received a response")
            finally:
                if blocker.poll() is None:
                    blocker.stdin.write("ROLLBACK;\n\\q\n")
                    blocker.stdin.flush()
        client.close()
        p.editor.close()
        p.deploy.close()
        process = start(binary, port)
        for item in ids:
            if client.call("GET", p.data("items", item))["value"] != "old":
                raise AssertionError("Uncommitted changes survived the crash")
        client.call("POST", p.path + "/batch", command)
        if any(client.call("GET", p.data("items", item))["value"] != "new" for item in ids):
            raise AssertionError("Retry after restart did not commit atomically")
        client.close()
        print("PASS isolated API process kill during active transaction, preserved data, credential reuse and retry")
    finally:
        stop(process)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True, help="Local NexusCore executable (test starts its own process)")
    parser.add_argument("--postgres-container", required=True, help="Local Docker PostgreSQL instance matching NEXUS_DATABASE_URL")
    args = parser.parse_args()
    run(args.server, args.postgres_container)
