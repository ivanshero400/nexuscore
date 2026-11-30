"""Private Twilio Verify recorder for a disposable source and restored deployment."""

import ipaddress
import json
import os
import re
import secrets
import time

from recovery import ROOT, cmd
from recovery_trust import require
from run_database_recovery import remove_database


class RestoreSmsGateway:
    def __init__(self, folder, go):
        self.folder = folder
        self.services = {}
        self.containers = {}
        self.code = f"{secrets.randbelow(1_000_000):06d}"
        self.binary = folder / "sms-gateway"
        self.crt, self.key = folder / "gateway.crt", folder / "gateway.key"
        cmd([go, "build", "-trimpath", "-o", self.binary, ROOT / "tests/testdata/sms_gateway/main.go"],
            env={**os.environ, "GOOS": "linux", "CGO_ENABLED": "0", "GOPROXY": "off"})
        self.binary.chmod(0o555)
        cmd(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=verify.twilio.com", "-addext", "subjectAltName=DNS:verify.twilio.com",
             "-addext", "extendedKeyUsage=serverAuth", "-keyout", self.key, "-out", self.crt])
        self.key.chmod(0o600)
        self.crt.chmod(0o444)

    def configure(self, limits):
        require(isinstance(limits, dict) and limits and not self.services and
                all(re.fullmatch("[a-f0-9]{24}", project) and type(cap) is int and 1 <= cap <= 10000
                    for project, cap in limits.items()), "Expected a one-time project SMS quota inventory")
        for project, cap in limits.items():
            self.services[project] = {"ACCOUNT_SID": "AC" + secrets.token_hex(16),
                                      "VERIFY_SERVICE": "VA" + secrets.token_hex(16),
                                      "AUTH_TOKEN": secrets.token_urlsafe(32), "MAX_PER_HOUR": str(cap)}

    def start(self, network, cleanup):
        require(cmd(["docker", "network", "inspect", "--format", "{{.Internal}}", network]).stdout.strip() == b"true",
                "Twilio recorder requires an internal network")
        config = {entry["VERIFY_SERVICE"]: {"sid": entry["ACCOUNT_SID"], "token": entry["AUTH_TOKEN"]}
                  for entry in self.services.values()}
        cidfile = self.folder / (network + ".sms.cid")
        cleanup.callback(remove_database, ["docker"], cidfile)
        cmd(["docker", "run", "--cidfile", cidfile, "--pull=never", "--network", network, "-d", "--read-only",
             "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop=ALL", "--security-opt=no-new-privileges",
             "--sysctl", "net.ipv4.ip_unprivileged_port_start=0", "-v", str(self.binary) + ":/run/gateway:ro",
             "-v", str(self.crt) + ":/run/gateway.crt:ro", "-v", str(self.key) + ":/run/gateway.key:ro",
             "-e", "SMS_FIXTURE_SERVICES", "-e", "SMS_FIXTURE_CODE", "--entrypoint", "/run/gateway", "alpine:3.23",
             ":443", "/run/gateway.crt", "/run/gateway.key"],
            env={**os.environ, "SMS_FIXTURE_SERVICES": json.dumps(config), "SMS_FIXTURE_CODE": self.code})
        container = cidfile.read_text().strip()
        require(not cmd(["docker", "port", container]).stdout.strip(), "Fixture gateway must not publish a port")
        for _ in range(80):
            if b"ready" in cmd(["docker", "logs", container]).stdout.splitlines():
                break
            time.sleep(0.05)
        else:
            raise AssertionError("Local TLS gateway did not become ready")
        networks = json.loads(cmd(["docker", "inspect", "--format", "{{json .NetworkSettings.Networks}}", container]).stdout)
        require(set(networks) == {network}, "Gateway left its deployment's internal network")
        address = ipaddress.IPv4Address(networks[network]["IPAddress"])
        self.containers[network] = (container, address)

    def core_settings(self, network, cleanup):
        if not self.services:
            return [], {}
        if network not in self.containers:
            self.start(network, cleanup)
        _, address = self.containers[network]
        args = ["--add-host", "verify.twilio.com:" + str(address), "-v", str(self.crt) + ":/run/sms-gateway.crt:ro",
                "-e", "SSL_CERT_FILE=/run/sms-gateway.crt", "-e", "SSL_CERT_DIR=/run/no-system-roots",
                "-e", "NO_PROXY=verify.twilio.com", "-e", "no_proxy=verify.twilio.com"]
        settings = {f"NEXUS_AUTH_{project.upper()}_TWILIO_{key}": value
                    for project, options in self.services.items() for key, value in options.items()}
        for key in settings:
            args.extend(["-e", key])
        return args, settings

    def counts(self, network, project):
        service = self.services[project]["VERIFY_SERVICE"]
        container, _ = self.containers[network]
        rows = cmd(["docker", "logs", container]).stdout.decode("ascii").splitlines()
        return {action: rows.count(service + " " + action) for action in ("sends", "checks")}
