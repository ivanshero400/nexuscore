#!/usr/bin/env python3
"""Verify logical restore inventory and failure handling on disposable internal Docker networks."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import subprocess
from tempfile import TemporaryDirectory

from run_queue_recovery import interrupt, local_docker


ROOT = Path(__file__).resolve().parents[1]
CONTROL = "inventory=control"
ACTIVE, ARCHIVED, PENDING, UNREGISTERED = (digit * 24 for digit in "1234")
TRANSIENT = ("auth_sessions", "auth_challenges", "auth_oauth_state", "auth_phone", "auth_passkey_flow")
USER = "90e00151-f17a-4ec5-86bb-3860a30a7684"
EMAIL = "fixture@example.test"

# This trusted snapshot uses the same schemas as a real installation. Synthetic
# markers exercise transient providers without contacting an identity provider.
SEED = f"""
INSERT INTO nexus.auth_users(id,email,password_hash,password_salt)
VALUES ('{USER}','{EMAIL}',decode('11','hex'),decode('22','hex'));
INSERT INTO nexus.auth_sessions VALUES ('session','{USER}',now()+interval '1 hour');
INSERT INTO nexus.auth_challenges(digest,email,purpose,expires_at)
VALUES ('challenge','{EMAIL}','magic',now()+interval '10 minutes');
INSERT INTO nexus.auth_oauth_state VALUES ('state','binding','oidc','fixture','nonce',now()+interval '10 minutes');
INSERT INTO nexus.auth_phone(digest,phone,realm,expires_at)
VALUES ('handle','+12025550123','fixture',now()+interval '10 minutes');
INSERT INTO nexus.auth_passkey_flow VALUES ('flow','register','session','{{}}',now()+interval '10 minutes');
INSERT INTO nexus.auth_passkeys(id,user_id,credential) VALUES ('passkey','{USER}','{{"fixture":true}}');
INSERT INTO nexus.auth_federated VALUES ('fixture','subject','{USER}');
INSERT INTO nexus.auth_phone_usage VALUES ('2025-01-01 00:00Z',7);
GRANT USAGE ON SCHEMA nexus TO inventory_observer;
GRANT SELECT ON ALL TABLES IN SCHEMA nexus TO inventory_observer;
"""

DURABLE = f"""
EXISTS (SELECT 1 FROM nexus.auth_users WHERE id='{USER}' AND email='{EMAIL}'
        AND password_hash=decode('11','hex') AND password_salt=decode('22','hex')),
EXISTS (SELECT 1 FROM nexus.auth_passkeys WHERE id='passkey' AND user_id='{USER}' AND credential='{{"fixture":true}}'::jsonb),
EXISTS (SELECT 1 FROM nexus.auth_federated WHERE realm='fixture' AND subject='subject' AND user_id='{USER}'),
EXISTS (SELECT 1 FROM nexus.auth_phone_usage WHERE hour='2025-01-01 00:00Z' AND messages=7)
"""


def require(value, message):
    if not value:
        raise AssertionError(message)


def snapshot(fault=None):
    control = (ROOT / "internal/store/migrations/control.sql").read_text()
    identity = (ROOT / "internal/identity/migration.sql").read_text()
    lines = [
        "CREATE ROLE inventory_observer LOGIN;", f'CREATE DATABASE "{CONTROL}";',
        rf"""\connect -reuse-previous=on "dbname='{CONTROL}'" """.strip(), control,
        "INSERT INTO nexus_control.instance VALUES (true,decode(repeat('aa',32),'hex'));",
        f"""INSERT INTO nexus_control.projects(id,name,status,family) VALUES
        ('{ACTIVE}','first','active','{ACTIVE}'), ('{ARCHIVED}','second','archived','{ARCHIVED}'),
        ('{PENDING}','third','provisioning','{PENDING}');""",
    ]
    for project in (ACTIVE, ARCHIVED, UNREGISTERED):
        if project == ARCHIVED and fault == "missing_database":
            continue
        database = "nx_" + project
        lines.extend([f"CREATE DATABASE {database};", rf"\connect {database}",
                      "CREATE SCHEMA nexus;", identity, SEED])
        if project == ARCHIVED and fault == "missing_flow_table":
            lines.append("DROP TABLE nexus.auth_passkey_flow;")
    return "\n".join([*lines, "-- PostgreSQL database cluster dump complete", ""])


PROJECT = re.compile(r"^Recovery project (nexus-restore-[a-f0-9]{24}),", re.MULTILINE)


@contextmanager
def isolated_restore(docker, env, ops, sql):
    with TemporaryDirectory(prefix="nexus-restore-inventory-") as tmp:
        dump = Path(tmp) / "fixture.sql"
        dump.write_text(sql)
        log = Path(tmp) / "restore.log"
        try:
            with log.open("wb") as out:
                p = subprocess.Popen([ops / "restore.sh", dump], cwd=ROOT, env=env,
                                     stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
                try:
                    status = p.wait(timeout=120)
                finally:
                    if p.poll() is None:
                        os.killpg(p.pid, signal.SIGKILL)
                        p.wait(timeout=10)
            match = PROJECT.search(log.read_text())
            require(match, "Restore did not allocate a dedicated recovery project")
            yield match.group(1), status
        finally:
            match = PROJECT.search(log.read_text()) if log.exists() else None
            if match:
                subprocess.run([*docker, "compose", "-p", match.group(1), "-f", ops / "restore.compose.yaml",
                                "down", "-v"], check=True, env=env, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=45)


def run(ops):
    docker = local_docker()
    env = {**os.environ, "DOCKER_HOST": docker[-1], "COMPOSE_DISABLE_ENV_FILE": "1",
           "NEXUS_RESTORE_CONTROL_DB": CONTROL,
           "NEXUS_RESTORE_USER": "inventory_observer", "NEXUS_RESTORE_PASSWORD": "unused-by-cleanup"}
    env.pop("DOCKER_CONTEXT", None)

    def output(*args):
        return subprocess.check_output([*docker, *args], env=env, stderr=subprocess.DEVNULL,
                                       text=True, timeout=15).strip()

    output("image", "inspect", "--format", "{{.Id}}", "postgres:17-alpine")
    cases = {}
    for fault in (None, "missing_database", "missing_flow_table"):
        with isolated_restore(docker, env, ops, snapshot(fault)) as (project, status):
            name = project + "-db-1"
            require(output("inspect", "--format", '{{index .Config.Labels "com.docker.compose.project"}}', name)
                    == project, "Recovery database is outside the fixture project")
            require(output("network", "inspect", "--format", "{{.Internal}}", project + "_isolated")
                    == "true", "Database recovery network must be internal")
            ports = json.loads(output("inspect", "--format", "{{json .HostConfig.PortBindings}}", name))
            require(not ports, "Recovery database published a host port")
            state = output("inspect", "--format", "{{.State.Status}}", name)
            if fault:
                require(status != 0 and state == "exited", f"Restore did not stop on {fault}")
                cases[fault] = {"restore_exit": status, "database_state": state}
                continue
            require(status == 0 and state == "running", "Valid mixed-inventory restore failed")
            counts = ", ".join(f"(SELECT count(*) FROM nexus.{table})" for table in TRANSIENT)
            observed = {}
            for project_id, label, expected in ((ACTIVE, "active", 0), (ARCHIVED, "archived", 0),
                                                (UNREGISTERED, "outside_registry", 1)):
                row = output("exec", "--user", "postgres", name, "psql", "-XqAtw",
                             "-U", "inventory_observer", "-d", "nx_" + project_id,
                             "-c", f"SELECT json_build_array({counts}, {DURABLE})")
                values = json.loads(row)
                require(values[:len(TRANSIENT)] == [expected] * len(TRANSIENT), f"{label} transient state differs")
                require(all(v is True for v in values[len(TRANSIENT):]), f"{label} durable state differs")
                observed[label] = dict(zip(TRANSIENT, values[:len(TRANSIENT)]))
            cases["mixed_inventory"] = {"transient_rows": observed, "durable_markers_preserved_per_database": 4,
                                        "unallocated_provisioning_accepted": True, "published_ports": 0}
    return {"status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
            "fixture": "trusted synthetic SQL using repository control and identity migrations",
            "control_database": CONTROL, "cases": cases}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ops-dir", type=Path, default=ROOT / "ops")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = json.dumps(run(args.ops_dir.resolve()), indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(result)
    print(result, end="")
