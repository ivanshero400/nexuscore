#!/usr/bin/env python3
"""Test a provider outage on disposable PostgreSQL with a private HTTPS provider fixture."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import tempfile

from run_database_recovery import remove_database
from run_queue_recovery import FixtureError, interrupt, local_docker, wait_database


SCENARIOS = {
    "paypal": ("TestPayPalOrderRecovery", "payment_recovery", "local HTTPS PayPal contract fixture"),
    "stripe": ("TestStripeRefundRecovery", "stripe_recovery", "local HTTPS Stripe contract fixture"),
    "sms": ("TestSMSProviderRecovery", "sms_recovery", "local HTTPS Twilio Verify contract fixture"),
}


def run(scenario):
    test_name, marker, provider = SCENARIOS[scenario]
    docker = local_docker()
    password = secrets.token_hex(32)
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix=f"nexus-{scenario}-recovery-") as directory:
        cidfile = Path(directory) / "postgres.cid"
        try:
            subprocess.run([*docker, "run", "--detach", "--pull=never", "--cidfile", str(cidfile),
                            "--publish", "127.0.0.1::5432", "--env", "POSTGRES_PASSWORD",
                            "--env", "POSTGRES_DB=nexus", "postgres:17-alpine"],
                           env={**os.environ, "POSTGRES_PASSWORD": password}, check=True,
                           timeout=60, stdout=subprocess.DEVNULL)
            cid = cidfile.read_text().strip()
            wait_database(docker, cid)
            bound = subprocess.check_output([*docker, "port", cid, "5432/tcp"], text=True, timeout=10).strip()
            host, port = bound.rsplit(":", 1)
            if host != "127.0.0.1" or not port.isdecimal():
                raise FixtureError("Disposable database must bind to IPv4 loopback")
            dsn = f"postgres://postgres:{password}@{bound}/nexus?sslmode=disable"
            args = ["go", "test", "-json", "-count=1", "-run", f"^{test_name}$", "./internal/server"]
            started = datetime.now(timezone.utc).isoformat()
            result = subprocess.run(args, cwd=root, env={**os.environ, "NEXUS_TEST_DSN": dsn,
                                    "NEXUS_TEST_DATABASE_URL": dsn}, capture_output=True, text=True, timeout=240)
            measurement = None
            passed = False
            for line in result.stdout.splitlines():
                event = json.loads(line)
                if event.get("Test") != test_name:
                    continue
                if event.get("Action") == "pass":
                    passed = True
                output = event.get("Output", "")
                if marker + " {" in output:
                    measurement = json.loads(output.split(marker + " ", 1)[1])
                if event.get("Action") == "output" and marker + "_test.go:" in output and measurement is None:
                    print(output.strip().replace(password, "[redacted]"), flush=True)
            if result.returncode or not passed or measurement is None:
                raise FixtureError(f"{test_name} did not pass with measured results")
            report = {"started_utc": started, "database_image": "postgres:17-alpine",
                      "provider": provider, "observed": measurement}
            return json.dumps(report, indent=2, allow_nan=False) + "\n"
        finally:
            remove_database(docker, cidfile)


def main(scenario=None):
    parser = argparse.ArgumentParser(description=__doc__)
    if scenario is None:
        parser.add_argument("scenario", choices=SCENARIOS)
    parser.add_argument("--output", type=Path)
    options = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = run(scenario or options.scenario)
    if options.output:
        options.output.write_text(report, encoding="utf-8")
    print(report, end="")


if __name__ == "__main__":
    main()
