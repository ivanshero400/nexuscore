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
ACTIVE, ARCHIVED, PENDING, UNREGISTERED, LEGACY = (digit * 24 for digit in "12345")
TRANSIENT = ("auth_sessions", "auth_challenges", "auth_oauth_state", "auth_phone", "auth_passkey_flow")
USER = "90e00151-f17a-4ec5-86bb-3860a30a7684"
REVIEW_USER = "90e00151-f17a-4ec5-86bb-3860a30a7685"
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
    project_schema = (ROOT / "internal/store/migrations/project.sql").read_text()
    identity = (ROOT / "internal/identity/migration.sql").read_text()
    definition = {"resources": [], "session_access": "assigned_role",
                  "policies": {"seller": {}, "buyer": {}, "former": {}}}
    tagged = json.dumps(["nexus.session_roles.v1", definition])
    lines = [
        "CREATE ROLE inventory_observer LOGIN;", "CREATE ROLE inventory_unprivileged;",
        f'CREATE DATABASE "{CONTROL}";',
        rf"""\connect -reuse-previous=on "dbname='{CONTROL}'" """.strip(), control,
        "INSERT INTO nexus_control.instance VALUES (true,decode(repeat('aa',32),'hex'));",
        f"""INSERT INTO nexus_control.projects(id,name,status,family) VALUES
        ('{ACTIVE}','first','active','{ACTIVE}'), ('{ARCHIVED}','second','archived','{ARCHIVED}'),
        ('{PENDING}','third','provisioning','{PENDING}'), ('{LEGACY}','legacy','active','{LEGACY}');""",
    ]
    for project in (ACTIVE, ARCHIVED, UNREGISTERED, LEGACY):
        if project == ARCHIVED and fault == "missing_database":
            continue
        database = "nx_" + project
        runtime, migrator = "nr_" + project, "nm_" + project
        lines.extend([f"CREATE ROLE {runtime}; CREATE ROLE {migrator};",
                      f"CREATE DATABASE {database} OWNER inventory_observer;", rf"\connect {database}",
                      "SET ROLE inventory_observer;", project_schema, identity, SEED,
                      f"GRANT USAGE ON SCHEMA nexus TO {runtime}, {migrator};"])
        if project in (ACTIVE, LEGACY):
            # Snapshots from before the review table was introduced.
            lines.append("DROP TABLE nexus.auth_role_reviews;")
        if project == LEGACY:
            # Genuine pre-membership projects used an untagged definition.
            lines.append("DROP TABLE nexus.auth_user_roles;")
        else:
            lines.extend([f"UPDATE nexus.state SET spec='{tagged}';",
                          f"INSERT INTO nexus.auth_user_roles VALUES ('{USER}','seller');"])
        if project in (ARCHIVED, UNREGISTERED):
            # One unresolved review survives. A current assignment for another
            # account supersedes its older review in the same snapshot.
            lines.extend([f"INSERT INTO nexus.auth_users(id) VALUES ('{REVIEW_USER}');",
                          f"INSERT INTO nexus.auth_role_reviews VALUES ('{REVIEW_USER}','buyer'), ('{USER}','former');",
                          f"GRANT SELECT ON nexus.auth_role_reviews TO {runtime};",
                          f"GRANT SELECT,DELETE ON nexus.auth_role_reviews TO {migrator};"])
        if project == ARCHIVED and fault == "missing_flow_table":
            lines.append("DROP TABLE nexus.auth_passkey_flow;")
        if project == ACTIVE and fault == "tagged_missing_membership_table":
            lines.append("DROP TABLE nexus.auth_user_roles;")
        lines.append("RESET ROLE;")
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
            restore_log = log.read_text()
            match = PROJECT.search(restore_log)
            require(match, "Restore did not allocate a dedicated recovery project")
            yield match.group(1), status, restore_log
        finally:
            match = PROJECT.search(log.read_text()) if log.exists() else None
            if match:
                subprocess.run([*docker, "compose", "-p", match.group(1), "-f", ops / "restore.compose.yaml",
                                "down", "-v"], check=True, env=env, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=45)


def role_state(query, project_id):
    if project_id == LEGACY:
        tables = query("""SELECT json_build_array(to_regclass('nexus.auth_user_roles'),
                                                  to_regclass('nexus.auth_role_reviews'))""")
        require(tables == [None, None], "Pre-membership tenant acquired authorization tables during offline restore")
        return {"pre_membership_schema": True}
    roles = query("""
        SELECT json_build_object(
            'assigned', (SELECT coalesce(jsonb_object_agg(user_id,role),'{}') FROM nexus.auth_user_roles),
            'pending', (SELECT coalesce(jsonb_object_agg(user_id,role),'{}') FROM nexus.auth_role_reviews),
            'owner', (SELECT pg_get_userbyid(relowner) FROM pg_catalog.pg_class
                      WHERE oid='nexus.auth_role_reviews'::regclass))
    """)
    outside = project_id == UNREGISTERED
    require(roles["assigned"] == ({USER: "seller"} if outside else {}),
            "Restored account assignments differ from expected inventory")
    expected_pending = {USER: "former" if outside else "seller"}
    if project_id in (ARCHIVED, UNREGISTERED):
        expected_pending[REVIEW_USER] = "buyer"
    require(roles["pending"] == expected_pending, "Pending restore decisions differ from expected inventory")
    require(roles["owner"] == "inventory_observer", "Restored review table lost its project table owner")
    privileges = query(f"""
        WITH roles(label, principal) AS (VALUES ('runtime','nr_{project_id}'), ('migrator','nm_{project_id}'),
                                                ('unprivileged','inventory_unprivileged')),
             privileges(p) AS (VALUES ('SELECT'),('INSERT'),('UPDATE'),('DELETE'),('TRUNCATE'),
                                      ('REFERENCES'),('TRIGGER'),('MAINTAIN'))
        SELECT json_object_agg(label, ARRAY(
            SELECT p FROM privileges WHERE CASE WHEN p IN ('INSERT','UPDATE','REFERENCES')
                THEN has_any_column_privilege(principal,'nexus.auth_role_reviews',p)
                ELSE has_table_privilege(principal,'nexus.auth_role_reviews',p) END
            ORDER BY p COLLATE "C")) FROM roles
    """)
    require(privileges == {"runtime": ["SELECT"], "migrator": ["DELETE", "SELECT"], "unprivileged": []},
            "Review table access differs from the intended recovery permissions")
    return {"assigned_rows": len(roles["assigned"]), "pending_rows": len(roles["pending"]),
            "verified_review_privileges": privileges}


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
    for fault in (None, "missing_database", "missing_flow_table", "tagged_missing_membership_table"):
        with isolated_restore(docker, env, ops, snapshot(fault)) as (project, status, restore_log):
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
                expected_error = {
                    "missing_database": f'database "nx_{ARCHIVED}" does not exist',
                    "missing_flow_table": 'relation "nexus.auth_passkey_flow" does not exist',
                    "tagged_missing_membership_table": "missing its account role table",
                }[fault]
                require(expected_error in restore_log, f"Restore stopped for an unexpected reason on {fault}")
                cases[fault] = {"restore_exit": status, "database_state": state}
                continue
            require(status == 0 and state == "running", "Valid mixed-inventory restore failed")
            counts = ", ".join(f"(SELECT count(*) FROM nexus.{table})" for table in TRANSIENT)
            observed = {}
            observed_roles = {}
            for project_id, label, expected in ((ACTIVE, "active", 0), (ARCHIVED, "archived", 0),
                                                (LEGACY, "legacy_pre_membership", 0),
                                                (UNREGISTERED, "outside_registry", 1)):
                def query(sql):
                    return json.loads(output("exec", "--user", "postgres", name, "psql", "-XqAtw",
                                             "-U", "inventory_observer", "-d", "nx_" + project_id, "-c", sql))

                values = query(f"SELECT json_build_array({counts}, {DURABLE})")
                require(values[:len(TRANSIENT)] == [expected] * len(TRANSIENT), f"{label} transient state differs")
                require(all(v is True for v in values[len(TRANSIENT):]), f"{label} durable state differs")
                observed[label] = dict(zip(TRANSIENT, values[:len(TRANSIENT)]))
                observed_roles[label] = role_state(query, project_id)
            cases["mixed_inventory"] = {"transient_rows": observed, "durable_markers_preserved_per_database": 4,
                                        "role_inventory": observed_roles,
                                        "unallocated_provisioning_accepted": True, "published_ports": 0}
    return {"status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
            "fixture": "trusted synthetic SQL using repository control, project and identity migrations",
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
