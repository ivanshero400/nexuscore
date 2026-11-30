#!/usr/bin/env python3
"""Verify logical restore inventory and failure handling on disposable internal Docker networks."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from run_queue_recovery import interrupt, local_docker


ROOT = Path(__file__).resolve().parents[1]
CONTROL = "inventory=control"
ACTIVE, ARCHIVED, PENDING, UNREGISTERED, LEGACY, PROVISIONING = (digit * 24 for digit in "123456")
OUTSIDE = (UNREGISTERED, PROVISIONING)
TRANSIENT = ("auth_sessions", "auth_challenges", "auth_oauth_state", "auth_phone", "auth_passkey_flow")
USER = "90e00151-f17a-4ec5-86bb-3860a30a7684"
REVIEW_USER = "90e00151-f17a-4ec5-86bb-3860a30a7685"
PASSWORD_ONLY_USER = "90e00151-f17a-4ec5-86bb-3860a30a7686"
PASSWORDLESS_USER = "90e00151-f17a-4ec5-86bb-3860a30a7687"
EMAIL = "fixture@example.test"
PENDING_EMAIL = "pending@example.test"
PASSWORDLESS_EMAIL = "passwordless@example.test"
# Distinct enrollment records let the inventory detect a credential moved between accounts.
ENROLLMENTS = (("0101", USER, 4), ("0102", USER, 8),
               ("0201", PASSWORD_ONLY_USER, 1), ("0301", PASSWORDLESS_USER, 0))
# Public IDs and distinct synthetic database digests. No fixture key authenticates a real service.
SERVICE_KEYS = [(ACTIVE, "a" * 24, "editor"), (ACTIVE, "b" * 24, "reader"),
                (ARCHIVED, "c" * 24, "role:seller"), (ARCHIVED, "d" * 24, "deploy"),
                (PENDING, "e" * 24, "writer"), (LEGACY, "f" * 24, "scheduler")]
LARGE_KEY_COUNT = 8192
LARGE_USER_COUNT = 4096


def inventory(keys):
    return {"version": 1, "keys": [{"project_id": project, "id": key_id, "role": role}
                                   for project, key_id, role in keys]}


# This trusted snapshot uses the same schemas as a real installation. Synthetic
# markers exercise transient providers without contacting an identity provider.
SEED = f"""
INSERT INTO nexus.auth_users(id,email,password_hash,password_salt)
VALUES ('{USER}','{EMAIL}',decode('11','hex'),decode('22','hex')),
       ('{PASSWORD_ONLY_USER}',NULL,decode('33','hex'),decode('44','hex')),
       ('{PASSWORDLESS_USER}','{PASSWORDLESS_EMAIL}',NULL,NULL);
INSERT INTO nexus.auth_sessions VALUES ('session','{USER}',now()+interval '1 hour');
INSERT INTO nexus.auth_challenges(digest,email,purpose,expires_at)
VALUES ('challenge','{EMAIL}','magic',now()+interval '10 minutes');
INSERT INTO nexus.auth_oauth_state VALUES ('state','binding','oidc','fixture','nonce',now()+interval '10 minutes');
INSERT INTO nexus.auth_phone(digest,phone,realm,expires_at)
VALUES ('handle','+12025550123','fixture',now()+interval '10 minutes');
INSERT INTO nexus.auth_passkey_flow VALUES ('flow','register','session','{{}}',now()+interval '10 minutes');
INSERT INTO nexus.auth_federated VALUES ('fixture','subject','{USER}');
"""

DURABLE = f"""
EXISTS (SELECT 1 FROM nexus.auth_users WHERE id='{USER}'),
EXISTS (SELECT 1 FROM nexus.auth_federated WHERE realm='fixture' AND subject='subject' AND user_id='{USER}')
"""


def require(value, message):
    if not value:
        raise AssertionError(message)


def snapshot(fault=None, *, large_keys=False, delayed_sms=False):
    control = (ROOT / "internal/store/migrations/control.sql").read_text()
    project_schema = (ROOT / "internal/store/migrations/project.sql").read_text()
    identity = (ROOT / "internal/identity/migration.sql").read_text()
    definition = {"resources": [], "session_access": "assigned_role",
                  "policies": {"seller": {}, "buyer": {}, "former": {}}}
    tagged = json.dumps(["nexus.session_roles.v1", definition])
    lines = [
        "CREATE ROLE inventory_observer LOGIN;",
        "CREATE ROLE inventory_dump LOGIN SUPERUSER;", "CREATE ROLE inventory_unprivileged;",
        f'CREATE DATABASE "{CONTROL}";',
        rf"""\connect -reuse-previous=on "dbname='{CONTROL}'" """.strip(), control,
        "INSERT INTO nexus_control.instance VALUES (true,decode(repeat('aa',32),'hex'));",
        f"""INSERT INTO nexus_control.projects(id,name,status,family) VALUES
        ('{ACTIVE}','first','active','{ACTIVE}'), ('{ARCHIVED}','second','archived','{ARCHIVED}'),
        ('{PENDING}','third','provisioning','{PENDING}'), ('{LEGACY}','legacy','active','{LEGACY}'),
        ('{PROVISIONING}','allocating','provisioning','{PROVISIONING}');""",
    ]
    if fault == "invalid_registry_status":
        lines.append(f"UPDATE nexus_control.projects SET status='unknown' WHERE id='{ARCHIVED}';")
    for project, key_id, role in SERVICE_KEYS:
        lines.append(f"INSERT INTO nexus_control.keys(project,id,role,digest) VALUES "
                     f"('{project}','{key_id}','{role}',sha256(convert_to('{key_id}','UTF8')));")
    if large_keys:
        lines.append(f"""
            INSERT INTO nexus_control.keys(project,id,role,digest)
            SELECT CASE WHEN n % 2 = 1 THEN '{ACTIVE}' ELSE '{ARCHIVED}' END,
                   id, 'reader', sha256(convert_to(id,'UTF8'))
            FROM (SELECT n, lpad(to_hex(n),24,'0') AS id
                  FROM generate_series(1,{LARGE_KEY_COUNT - len(SERVICE_KEYS)}) n) generated;
        """)
    for project in (ACTIVE, ARCHIVED, UNREGISTERED, LEGACY, PROVISIONING):
        if project == ARCHIVED and fault == "missing_database":
            continue
        database = "nx_" + project
        runtime, migrator = "nr_" + project, "nm_" + project
        # The fixture replays a historical ledger from before UTC normalization.
        # The separate SMS quota migration is installed by the restore script.
        lines.extend([f"CREATE ROLE {runtime} LOGIN; CREATE ROLE {migrator};",
                      f"CREATE DATABASE {database} OWNER inventory_observer;", rf"\connect {database}",
                      "SET ROLE inventory_observer;", project_schema, identity, SEED,
                      f"GRANT USAGE ON SCHEMA nexus TO {runtime}, {migrator};",
                      f"GRANT SELECT, INSERT, UPDATE, DELETE ON nexus.auth_phone_usage TO {runtime};"])
        for credential_id, user, counter in ENROLLMENTS:
            lines.append("INSERT INTO nexus.auth_passkeys(id,user_id,credential) VALUES "
                         f"(decode('{credential_id}','hex'),'{user}',jsonb_build_object('fixture_count',{counter}));")
        if project != LEGACY:
            lines.append("INSERT INTO nexus.auth_phone_usage VALUES ('2025-01-01 00:00Z',7);")
        if project in (ACTIVE, ARCHIVED, UNREGISTERED):
            count = 12001 if project == ACTIVE else 9
            # A Kathmandu bucket opened at :15 UTC. In the delayed case all
            # source reservations predate the simulated shared cutoff at :59.
            bucket = ("date_trunc('hour',now(),'UTC') - interval '45 minutes'" if delayed_sms else
                      "date_trunc('hour',now(),'Asia/Kathmandu')")
            lines.append(f"INSERT INTO nexus.auth_phone_usage VALUES ({bucket},{count});")
        lines.append("CREATE TABLE public.inventory_snapshot_sms AS TABLE nexus.auth_phone_usage;")
        if project == ARCHIVED and fault is None and not delayed_sms:
            migration = (ROOT / "ops/smsquota/migration.sql").read_text()
            lines.extend(["BEGIN;", migration, "COMMIT;"])
        lines.append("""
            CREATE TABLE public.inventory_original_sms_hold AS
            SELECT convert_from(substring(tgargs FROM 1 FOR octet_length(tgargs)-1),'UTF8')::bigint AS epoch
              FROM pg_trigger WHERE tgrelid='nexus.auth_phone_usage'::regclass AND tgname='canonical_sms_hour'
                AND tgnargs=1;
        """)
        if project == LEGACY and fault is None:
            lines.extend(["ALTER TABLE nexus.auth_phone_usage DROP CONSTRAINT auth_phone_usage_pkey, "
                          "ALTER COLUMN hour SET NOT NULL;",
                          "CREATE UNIQUE INDEX inventory_sms_hour ON nexus.auth_phone_usage(hour);"])
        if project in (ACTIVE, LEGACY):
            # Snapshots from before the review table was introduced.
            lines.append("DROP TABLE nexus.auth_role_reviews, nexus.auth_email_reviews;")
        if project == LEGACY:
            # Genuine pre-membership projects used an untagged definition.
            lines.append("DROP TABLE nexus.auth_user_roles;")
        else:
            lines.extend([f"UPDATE nexus.state SET spec='{tagged}';",
                          f"INSERT INTO nexus.auth_user_roles VALUES ('{USER}','seller');"])
        if project == ARCHIVED or project in OUTSIDE:
            # One unresolved review survives. A current assignment for another
            # account supersedes its older review in the same snapshot.
            lines.extend([f"INSERT INTO nexus.auth_users(id) VALUES ('{REVIEW_USER}');",
                          f"INSERT INTO nexus.auth_role_reviews VALUES ('{REVIEW_USER}','buyer'), ('{USER}','former');",
                          f"INSERT INTO nexus.auth_email_reviews VALUES ('{REVIEW_USER}','{PENDING_EMAIL}');",
                          f"GRANT SELECT ON nexus.auth_role_reviews, nexus.auth_email_reviews TO {runtime};",
                          f"GRANT SELECT,DELETE ON nexus.auth_role_reviews TO {migrator};"])
        if project == ARCHIVED:
            # Exact active/held duplicates can occur when ingesting a historical snapshot.
            if fault == "email_review_address_conflict":
                lines.append(f"UPDATE nexus.auth_email_reviews SET email='{EMAIL}' WHERE user_id='{REVIEW_USER}';")
            else:
                held = "different@example.test" if fault == "email_review_account_conflict" else EMAIL
                lines.append(f"INSERT INTO nexus.auth_email_reviews VALUES ('{USER}','{held}');")
        if large_keys and project == ACTIVE:
            lines.append(f"""
                INSERT INTO nexus.auth_users(id,email,password_hash,password_salt)
                SELECT md5('inventory-user-' || n)::uuid, 'bulk-' || n || '@example.test',
                       decode('55','hex'), decode('66','hex') FROM generate_series(1,{LARGE_USER_COUNT}) n;
            """)
        if project == ARCHIVED and fault == "missing_flow_table":
            lines.append("DROP TABLE nexus.auth_passkey_flow;")
        if project == ARCHIVED and fault == "missing_passkey_table":
            lines.append("DROP TABLE nexus.auth_passkeys;")
        if project == ARCHIVED and fault == "missing_sms_usage":
            lines.append("DROP TABLE nexus.auth_phone_usage;")
        if project == ARCHIVED and fault == "malformed_sms_usage":
            lines.append("ALTER TABLE nexus.auth_phone_usage ALTER COLUMN hour TYPE timestamp USING hour AT TIME ZONE 'UTC';")
        if project == ARCHIVED and fault == "partial_sms_index":
            lines.extend(["ALTER TABLE nexus.auth_phone_usage DROP CONSTRAINT auth_phone_usage_pkey, "
                          "ALTER COLUMN hour SET NOT NULL;",
                          "CREATE UNIQUE INDEX inventory_sms_hour ON nexus.auth_phone_usage(hour) WHERE messages > 0;"])
        if project == ARCHIVED and fault == "malformed_canonical_trigger":
            lines.append("""
                CREATE FUNCTION nexus.inventory_wrong_trigger() RETURNS trigger LANGUAGE plpgsql AS
                    $$ BEGIN RETURN NEW; END; $$;
                CREATE TRIGGER canonical_sms_hour BEFORE INSERT ON nexus.auth_phone_usage
                    FOR EACH ROW EXECUTE FUNCTION nexus.inventory_wrong_trigger();
            """)
        if project == ARCHIVED and fault == "malformed_canonical_hold":
            lines.append("""
                CREATE FUNCTION nexus.canonical_sms_hour() RETURNS trigger LANGUAGE plpgsql AS
                    $$ BEGIN RETURN NEW; END; $$;
                CREATE TRIGGER canonical_sms_hour BEFORE INSERT OR DELETE ON nexus.auth_phone_usage
                    FOR EACH ROW EXECUTE FUNCTION nexus.canonical_sms_hour('1');
            """)
        if project == ACTIVE and fault == "tagged_missing_membership_table":
            lines.append("DROP TABLE nexus.auth_user_roles;")
        lines.append("RESET ROLE;")
    return "\n".join([*lines, "-- PostgreSQL database cluster dump complete", ""])


PROJECT = re.compile(r"^Recovery project (nexus-restore-[a-f0-9]{24}),", re.MULTILINE)


@contextmanager
def isolated_restore(docker, env, ops, sql, inventory_text=None, *, fail_cleanup=False):
    with TemporaryDirectory(prefix="nexus-restore-inventory-") as tmp:
        dump = Path(tmp) / "fixture.sql"
        dump.write_text(sql)
        settings = env.copy()
        if fail_cleanup:
            # Simulate failure to unlink the staged inventory after an SQL error.
            # All files stay inside this fixture and are removed by TemporaryDirectory.
            shim = Path(tmp) / "rm"
            shim.write_text("#!/bin/sh\ncase \"$3\" in \"$TMPDIR\"/nexus-restore-keys.*) "
                            "echo fixture_unlink_failed >&2; exit 1;; esac\nexec /bin/rm \"$@\"\n")
            shim.chmod(0o700)
            settings.update(TMPDIR=tmp, PATH=tmp + os.pathsep + settings["PATH"])
        settings.pop("NEXUS_RESTORE_KEY_INVENTORY", None)
        if inventory_text is not None:
            policy_file = Path(tmp) / "approved.json"
            with os.fdopen(os.open(policy_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
                out.write(inventory_text)
            settings["NEXUS_RESTORE_KEY_INVENTORY"] = str(policy_file)
        log = Path(tmp) / "restore.log"
        try:
            with log.open("wb") as out:
                p = subprocess.Popen([ops / "restore.sh", dump], cwd=ROOT, env=settings,
                                     stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
                try:
                    status = p.wait(timeout=120)
                finally:
                    if p.poll() is None:
                        os.killpg(p.pid, signal.SIGKILL)
                        p.wait(timeout=10)
            restore_log = log.read_text()
            match = PROJECT.search(restore_log)
            yield match.group(1) if match else None, status, restore_log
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
    outside = project_id in OUTSIDE
    require(roles["assigned"] == ({USER: "seller"} if outside else {}),
            "Restored account assignments differ from expected inventory")
    expected_pending = {USER: "former" if outside else "seller"}
    if project_id == ARCHIVED or project_id in OUTSIDE:
        expected_pending[REVIEW_USER] = "buyer"
    require(roles["pending"] == expected_pending, "Pending restore decisions differ from expected inventory")
    require(roles["owner"] == "inventory_observer", "Restored review table lost its project table owner")
    privileges = review_privileges(query, project_id, "auth_role_reviews")
    require(privileges == {"runtime": ["SELECT"], "migrator": ["DELETE", "SELECT"], "unprivileged": []},
            "Review table access differs from the intended recovery permissions")
    return {"assigned_rows": len(roles["assigned"]), "pending_rows": len(roles["pending"]),
            "verified_review_privileges": privileges}


def review_privileges(query, project_id, table):
    return query(f"""
        WITH roles(label, principal) AS (VALUES ('runtime','nr_{project_id}'), ('migrator','nm_{project_id}'),
                                                ('unprivileged','inventory_unprivileged')),
             privileges(p) AS (VALUES ('SELECT'),('INSERT'),('UPDATE'),('DELETE'),('TRUNCATE'),
                                      ('REFERENCES'),('TRIGGER'),('MAINTAIN'))
        SELECT json_object_agg(label, ARRAY(
            SELECT p FROM privileges WHERE CASE WHEN p IN ('INSERT','UPDATE','REFERENCES')
                THEN has_any_column_privilege(principal,'nexus.{table}',p)
                ELSE has_table_privilege(principal,'nexus.{table}',p) END
            ORDER BY p COLLATE "C")) FROM roles
    """)



def email_state(query, project_id):
    outside = project_id in OUTSIDE
    values = query(f"""
        SELECT json_build_object(
            'users', (SELECT json_object_agg(id, json_build_array(email, encode(password_hash,'hex'),
                        encode(password_salt,'hex'))) FROM nexus.auth_users),
            'held', (SELECT coalesce(jsonb_object_agg(user_id,email),'{{}}') FROM nexus.auth_email_reviews),
            'owner', (SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid='nexus.auth_email_reviews'::regclass),
            'columns', (SELECT array_agg(attname ORDER BY attname) FROM pg_attribute
                       WHERE attrelid='nexus.auth_email_reviews'::regclass AND attnum > 0 AND NOT attisdropped))
    """)
    empty = [None, None, None]
    expected_users = {USER: [EMAIL, "11", "22"] if outside else empty,
                      PASSWORD_ONLY_USER: [None, "33", "44"] if outside else empty,
                      PASSWORDLESS_USER: [PASSWORDLESS_EMAIL, None, None] if outside else empty}
    held = {} if outside else {USER: EMAIL, PASSWORDLESS_USER: PASSWORDLESS_EMAIL}
    if project_id == ARCHIVED or outside:
        expected_users[REVIEW_USER] = empty
        held[REVIEW_USER] = PENDING_EMAIL
    require(values["users"] == expected_users, "Unexpected account identity, live email or password verifier")
    require(values["held"] == held and values["columns"] == ["email", "user_id"], "Historical email inventory differs")
    require(values["owner"] == "inventory_observer", "Historical email table lost its project owner")
    privileges = review_privileges(query, project_id, "auth_email_reviews")
    require(privileges == {"runtime": ["SELECT"], "migrator": [], "unprivileged": []},
            "Historical email table permissions differ")
    return {"accounts": len(expected_users), "held_addresses": len(held),
            "snapshot_passwords": 2 if outside else 0, "verified_review_privileges": privileges}


def tenant_query(output, recovery, project_id, sql, *, runtime=False):
    user = "nr_" + project_id if runtime else "inventory_observer"
    return json.loads(output("exec", "--user", "postgres", recovery + "-db-1", "psql", "-XqAtw",
                             "-v", "ON_ERROR_STOP=1", "-U", user, "-d", "nx_" + project_id, "-c", sql))


def sms_state(query, project_id):
    state = query("""
        WITH triggers AS (
          SELECT t.*, p.proowner=c.relowner AND NOT p.prosecdef AND p.proconfig=ARRAY['search_path=pg_catalog']
                 AND NOT has_function_privilege('inventory_unprivileged',p.oid,'EXECUTE')
                 AND NOT has_function_privilege('nr_'||substr(current_database(),4),p.oid,'EXECUTE')
                 AND NOT has_function_privilege('nm_'||substr(current_database(),4),p.oid,'EXECUTE') AS restricted
            FROM pg_trigger t JOIN pg_proc p ON t.tgfoid=p.oid JOIN pg_class c ON t.tgrelid=c.oid
           WHERE t.tgrelid='nexus.auth_phone_usage'::regclass AND NOT t.tgisinternal
        )
        SELECT json_build_object(
            'changed_rows', (SELECT count(*) FROM public.inventory_snapshot_sms s
                             FULL JOIN nexus.auth_phone_usage u USING(hour)
                             WHERE s.messages IS DISTINCT FROM u.messages),
            'messages', ARRAY(SELECT messages FROM nexus.auth_phone_usage ORDER BY messages),
            'nonaligned', (SELECT count(*) FROM nexus.auth_phone_usage WHERE hour<>date_trunc('hour',hour,'UTC')),
            'canonical', (SELECT restricted AND tgenabled='O' AND tgtype=15
                                    AND tgfoid=to_regprocedure('nexus.canonical_sms_hour()')
                            FROM triggers WHERE tgname='canonical_sms_hour'),
            'upgrade_hold', (SELECT CASE tgnargs WHEN 0 THEN NULL ELSE
                                convert_from(substring(tgargs FROM 1 FOR octet_length(tgargs)-1),'UTF8')::bigint END
                                FROM triggers WHERE tgname='canonical_sms_hour'),
            'guard', (SELECT json_build_object(
                'cutoff', convert_from(substring(tgargs from 1 for octet_length(tgargs)-1),'UTF8'),
                'installed', restricted AND tgenabled='O' AND tgtype=7 AND tgnargs=1
                       AND tgfoid=to_regprocedure('nexus.guard_recovery_sms_hour()'))
                FROM triggers WHERE tgname='guard_recovery_sms_hour'))
    """)
    expected = {ACTIVE: [7, 12001], ARCHIVED: [7, 9], LEGACY: [], UNREGISTERED: [7, 9], PROVISIONING: [7]}
    require(state["changed_rows"] == 0 and state["messages"] == expected[project_id],
            "Restore changed SMS accounting for a tenant")
    require(state["nonaligned"] == int(project_id in (ACTIVE, ARCHIVED, UNREGISTERED)),
            "Legacy fractional-offset SMS history differs from the snapshot")
    guard = state["guard"]
    if project_id in OUTSIDE:
        require(guard is None and state["canonical"] is None, "Restore installed quota rules outside its tenant inventory")
        return {"snapshot_counts": state["messages"], "nonaligned_snapshot_rows": state["nonaligned"]}
    require(state["canonical"] is True, "Invalid canonical quota trigger, owner or permissions")
    hold = state["upgrade_hold"]
    original = query("SELECT coalesce(to_json((SELECT epoch FROM public.inventory_original_sms_hold)),'null'::json)")
    require(hold == original, "Restore created or changed the original quota migration hold")
    if project_id == ARCHIVED:
        require(isinstance(hold, int) and hold > 0 and hold % 3600 == 0, "Expected the archived tenant's original UTC hold")
    require(guard and guard["installed"] and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", guard["cutoff"]),
            "Invalid SMS recovery trigger, permissions or UTC cutoff")
    # Run both statements of the previous API under the real tenant runtime
    # role. Roll back each transaction to keep the restored evidence intact.
    probes = {}
    for zone in ("UTC", "Asia/Kathmandu", "America/St_Johns"):
        observed = query(f"""BEGIN;
            SET LOCAL TIME ZONE '{zone}';
            DELETE FROM nexus.auth_phone_usage WHERE hour<date_trunc('hour',now());
            WITH admitted AS (
                INSERT INTO nexus.auth_phone_usage AS u(hour,messages) VALUES(date_trunc('hour',now()),1)
                ON CONFLICT(hour) DO UPDATE SET messages=u.messages+1 WHERE u.messages<10000 RETURNING hour
            )
            SELECT json_build_object('zone', current_setting('TimeZone'), 'role', current_user,
                'held', date_trunc('hour',clock_timestamp(),'UTC')<='{guard["cutoff"]}'::timestamptz,
                'admissions', (SELECT count(*) FROM admitted),
                'noncanonical', (SELECT count(*) FROM admitted WHERE hour<>date_trunc('hour',hour,'UTC')));
            ROLLBACK;""", runtime=True)
        require(observed["zone"] == zone and observed["role"] == "nr_" + project_id, "Incorrect probe role or timezone")
        require(observed["noncanonical"] == 0 and (not observed["held"] or observed["admissions"] == 0),
                "Legacy runtime quota reservation bypassed the recovered UTC budget")
        probes[zone] = {"in_held_hour": observed["held"], "admissions": observed["admissions"]}
    return {"snapshot_counts": state["messages"], "nonaligned_snapshot_rows": state["nonaligned"],
            "cutoff": guard["cutoff"], "canonical_trigger_verified": True, "upgrade_hold_hour_unix": hold,
            "legacy_runtime_probes": probes}


def large_email_state(output, recovery):
    # Bidirectional equality detects gaps, unexpected rows and swapped bindings.
    state = tenant_query(output, recovery, ACTIVE, f"""
        WITH expected(id,email) AS (
            SELECT md5('inventory-user-' || n)::uuid, 'bulk-' || n || '@example.test'
            FROM generate_series(1,{LARGE_USER_COUNT}) n
            UNION ALL VALUES ('{USER}'::uuid,'{EMAIL}'), ('{PASSWORDLESS_USER}'::uuid,'{PASSWORDLESS_EMAIL}')
        )
        SELECT json_build_array(
            (SELECT count(*) FROM expected e FULL JOIN nexus.auth_email_reviews h
             ON e.id=h.user_id AND e.email=h.email WHERE e.id IS NULL OR h.user_id IS NULL),
            (SELECT count(*) FROM nexus.auth_users WHERE email IS NOT NULL
                  OR password_hash IS NOT NULL OR password_salt IS NOT NULL),
            (SELECT count(*) FROM nexus.auth_users),
            (SELECT count(*) FROM nexus.auth_users WHERE id='{PASSWORD_ONLY_USER}'))
    """)
    require(state == [0, 0, LARGE_USER_COUNT + 3, 1], "Large restore account or verifier inventory differs")
    return {"accounts": LARGE_USER_COUNT + 3, "held_addresses": LARGE_USER_COUNT + 2, "live_passwords": 0}


def key_state(output, recovery, expected):
    name = recovery + "-db-1"
    # Supply the control name as a literal value even when it contains '='.
    raw = output("exec", "--user", "postgres", "-e", "PGDATABASE=" + CONTROL, name,
                 "psql", "-XqAtw", "-U", "inventory_dump", "-c", """
        SELECT json_build_object(
          'marker',(SELECT json_agg(generation) FROM nexus_control.key_recovery WHERE singleton),
          'rows',(SELECT coalesce(json_agg(json_build_array(project,id,role,encode(digest,'hex')) ORDER BY id),
                                  '[]'::json) FROM nexus_control.keys))
    """)
    state = json.loads(raw)
    generation = recovery.removeprefix("nexus-restore-")
    require(state["marker"] == [generation], "Restored cluster did not have its own service key generation")
    expected_rows = [[project, key_id, role, hashlib.sha256(key_id.encode("ascii")).hexdigest()]
                     for project, key_id, role in sorted(expected, key=lambda item: item[1])]
    require(state["rows"] == expected_rows, "Recovered keys differ from the independently approved triples")
    return {"retained_keys": len(expected_rows), "generation_matches_cluster": True}


def verify_key_inputs(docker, env, output, ops):
    cases = {}
    source = snapshot()
    approved = [SERVICE_KEYS[0], SERVICE_KEYS[2]]
    approved.extend((ACTIVE if n % 2 else ARCHIVED, f"{n:024x}", "reader")
                    for n in range(1, LARGE_KEY_COUNT - len(SERVICE_KEYS) + 1) if n % 4 in (1, 2))
    require(len(approved) == 4096, "Unexpected approved inventory count")
    policy = json.dumps(inventory(approved), separators=(",", ":"))
    large_snapshot = snapshot(large_keys=True)
    start = monotonic()
    with isolated_restore(docker, env, ops, large_snapshot, policy) as (first, status, _):
        elapsed = round(monotonic() - start, 3)
        require(first and status == 0, "Allowlisted service key restore failed")
        cases["approved_keys"] = {**key_state(output, first, approved), "snapshot_keys": LARGE_KEY_COUNT,
                                  "inventory_entries": len(approved), "inventory_bytes": len(policy.encode("utf-8")),
                                  "restore_elapsed_seconds": elapsed, "email_inventory": large_email_state(output, first)}
        first_sms = sms_state(partial(tenant_query, output, first, ACTIVE), ACTIVE)
        first_archived = sms_state(partial(tenant_query, output, first, ARCHIVED), ARCHIVED)
        # Capture the actual recovered control marker and retained key rows for another logical restore.
        dump_command = ("exec", "--user", "postgres", first + "-db-1", "pg_dumpall", "-w", "-U", "inventory_dump")
        recovered_dump = output(*dump_command)
        # PostgreSQL 17 records the original bootstrap role as grantor of this
        # operator-added global membership. A new cluster has a different bootstrap role.
        bootstrap = "recovery_" + first.removeprefix("nexus-restore-")
        output("exec", "--user", "postgres", first + "-db-1", "psql", "-XqAtw", "-v", "ON_ERROR_STOP=1",
               "-U", "inventory_dump", "-d", "postgres", "-c",
               f"SET ROLE {bootstrap}; GRANT pg_read_all_data TO inventory_observer")
        grantor_dump = output(*dump_command)
    with isolated_restore(docker, env, ops, recovered_dump) as (second, status, _):
        require(second and second != first and status == 0, "Repeat logical restore failed")
        second_sms = sms_state(partial(tenant_query, output, second, ACTIVE), ACTIVE)
        second_archived = sms_state(partial(tenant_query, output, second, ARCHIVED), ARCHIVED)
        require(second_sms["cutoff"] > first_sms["cutoff"], "Repeat restore retained an old SMS cutoff")
        require(second_archived["upgrade_hold_hour_unix"] == first_archived["upgrade_hold_hour_unix"],
                "Repeat restore changed the archived tenant's original quota migration hold")
        cases["repeat_restore"] = {**key_state(output, second, []), "generation_replaced": True,
                                   "email_inventory": large_email_state(output, second),
                                   "sms_cutoff_advanced": True, "sms_inventory": second_sms,
                                   "archived_snapshot_hold_unix": second_archived["upgrade_hold_hour_unix"]}

    with isolated_restore(docker, env, ops, grantor_dump) as (recovery, status, log):
        require(recovery and status != 0 and 'must have the ADMIN option on role "pg_read_all_data"' in log,
                "Expected PostgreSQL to reject the historical global grantor on the new cluster")
        state = output("inspect", "--format", "{{.State.Status}}", recovery + "-db-1")
        require(state == "exited", "A failed global membership replay left the recovery database running")
        cases["custom_bootstrap_global_membership"] = {"restore_exit": status, "database_state": state,
                                                      "role": "pg_read_all_data", "replayed": False}

    invalid = {"malformed_inventory": '{"version":1,"keys":',
               "duplicate_inventory_id": json.dumps(inventory([approved[0], approved[0]]))}
    for label, content in invalid.items():
        with isolated_restore(docker, env, ops, source, content) as (project, status, log):
            require(status != 0 and project is None and "invalid service key inventory" in log.lower(),
                    f"Expected {label} to stop before allocation")
            cases[label] = {"restore_exit": status, "allocated_recovery_project": False}
    project_id, key_id, _ = approved[0]
    for label, wrong in (("inventory_role_mismatch", (project_id, key_id, "reader")),
                         ("inventory_project_mismatch", (ARCHIVED, key_id, "editor"))):
        fail_cleanup = label == "inventory_role_mismatch"
        policy_text = json.dumps(inventory([approved[1], wrong]))
        with isolated_restore(docker, env, ops, source, policy_text, fail_cleanup=fail_cleanup) as (project, status, log):
            require(project and status != 0 and "service key inventory contains a key absent" in log.lower(),
                    f"Expected {label} to fail when matching the snapshot")
            state = output("inspect", "--format", "{{.State.Status}}", project + "-db-1")
            require(state == "exited", f"Partial recovery left running for {label}")
            cases[label] = {"restore_exit": status, "database_state": state}
            if fail_cleanup:
                require("fixture_unlink_failed" in log, "The cleanup failure was not exercised")
                cases[label]["temporary_file_unlink_failed"] = True
    return cases


def delayed_sms_restore(docker, env, output, ops, prior):
    # Shift only the operator's single cluster-wide cutoff query. Its COPY,
    # staged tenant SQL, migration and all runtime clocks execute unchanged.
    with TemporaryDirectory(prefix="nexus-delayed-sms-") as directory:
        folder = Path(directory)
        docker_path = shutil.which("docker", path=env["PATH"])
        require(docker_path, "Could not resolve the Docker client")
        marker = folder / "sampled"
        shim = folder / "docker"
        shim.write_text(f"""#!/usr/bin/env python3
import os, subprocess, sys
args = sys.argv[1:]
real = {docker_path!r}
if 'psql' in args and 'PGDATABASE=postgres' in args and '-qAt' in args:
    sql = sys.stdin.buffer.read()
    probe = b"SELECT to_char(clock_timestamp() AT TIME ZONE 'UTC',"
    if sql.count(probe) != 1:
        sys.exit("Unexpected operator cutoff query")
    with open({str(marker)!r}, 'xb') as out:
        out.write(b'one cutoff sample')
    replacement = b"SELECT to_char((date_trunc('hour',clock_timestamp(),'UTC') - interval '1 microsecond') AT TIME ZONE 'UTC',"
    sys.exit(subprocess.run([real, *args], input=sql.replace(probe,replacement)).returncode)
os.execv(real, [real, *args])
""")
        shim.chmod(0o700)
        settings = {**env, "PATH": directory + os.pathsep + env["PATH"]}
        with isolated_restore(docker, settings, ops, snapshot(delayed_sms=True)) as (project, status, _):
            require(project and status == 0 and marker.exists(), "Could not restore the delayed-tenant fixture")
            query = partial(tenant_query, output, project, ACTIVE)
            before = query("""
                WITH args AS (SELECT tgname, tgnargs, tgargs FROM pg_trigger
                              WHERE tgrelid='nexus.auth_phone_usage'::regclass),
                     current_bucket AS (SELECT date_trunc('hour', clock_timestamp(),'UTC') AS hour)
                SELECT json_build_object(
                    'cutoff', (SELECT convert_from(substring(tgargs FROM 1 FOR octet_length(tgargs)-1),'UTF8')
                               FROM args WHERE tgname='guard_recovery_sms_hour'),
                    'current_utc_hour',current_bucket.hour, 'hold_args', (SELECT tgnargs FROM args WHERE tgname='canonical_sms_hour'),
                    'snapshot_rows', (SELECT json_agg(json_build_array(hour,messages) ORDER BY hour)
                                      FROM nexus.auth_phone_usage))
                FROM current_bucket;
            """)
            hour = datetime.fromisoformat(before["current_utc_hour"])
            cutoff = datetime.fromisoformat(before["cutoff"])
            assert_time = hour.timestamp() - cutoff.timestamp()
            require(0 < assert_time < 0.001, "Delayed restore crossed a real UTC hour during fixture setup; retry")
            legacy = before["snapshot_rows"]
            require([row[1] for row in legacy] == [7, 12001] and
                    datetime.fromisoformat(legacy[1][0]).timestamp() == hour.timestamp() - 2700,
                    "Expected a spent legacy bucket within the final hour before the common cutoff")
            require(before["hold_args"] == int(prior), "Unexpected first-install quota hold on delayed tenant")
            # This is the previous runtime's transaction under the tenant role.
            # As in the API, success commits and a quota denial rolls back.
            admitted = []
            for n, zone in enumerate(("Asia/Kathmandu", "UTC")):
                allowed = n == 0 and not prior
                outcome = query(f"""BEGIN;
                    SET LOCAL TIME ZONE '{zone}';
                    DELETE FROM nexus.auth_phone_usage WHERE hour<date_trunc('hour',now());
                    WITH reserved AS (INSERT INTO nexus.auth_phone_usage AS u(hour,messages)
                        VALUES(date_trunc('hour',now()),1) ON CONFLICT(hour)
                        DO UPDATE SET messages=u.messages+1 WHERE u.messages<1 RETURNING hour,messages)
                    SELECT json_build_object('role', current_user, 'zone', current_setting('TimeZone'),
                        'rows', coalesce((SELECT json_agg(json_build_array(hour,messages)) FROM reserved),'[]'));
                    {'COMMIT' if allowed else 'ROLLBACK'};""", runtime=True)
                rows = outcome["rows"]
                require(outcome["role"] == "nr_" + ACTIVE and outcome["zone"] == zone and
                        len(rows) == int(allowed), "Legacy runtime reservation had an unexpected result")
                if allowed:
                    require(datetime.fromisoformat(rows[0][0]) == hour and rows[0][1] == 1, "Incorrect UTC ledger entry")
                admitted.append(len(rows))
            after = query("""
                SELECT json_build_object('clock_hour',date_trunc('hour',clock_timestamp(),'UTC'),
                    'rows',(SELECT json_agg(json_build_array(hour,messages) ORDER BY hour) FROM nexus.auth_phone_usage));
            """)
            require(datetime.fromisoformat(after["clock_hour"]) == hour, "UTC hour changed during reservation checks; retry")
            current = [row[1] for row in after["rows"] if datetime.fromisoformat(row[0]) == hour]
            require(current == ([] if prior else [1]), "Unexpected final UTC reservation counter")
            return {"case": "first canonical installation on a legacy tenant after the shared UTC cutoff",
                    "fixture_clock": "Only the isolated operator cutoff sample is set to the end of the previous UTC hour.",
                    **before, "legacy_runtime_timezones": ["Asia/Kathmandu", "UTC"],
                    "cap": 1, "reservations_returned": admitted, "final_ledger_rows": after["rows"],
                    "provider_contacted": False}


def run(ops, delayed_sms=None):
    restore_digest = hashlib.sha256((ops / "restore.sh").read_bytes()).hexdigest()
    migration_path = ops / "smsquota/migration.sql"
    migration_digest = hashlib.sha256(migration_path.read_bytes()).hexdigest()
    docker = local_docker()
    env = {**os.environ, "DOCKER_HOST": docker[-1], "COMPOSE_DISABLE_ENV_FILE": "1",
           "NEXUS_RESTORE_CONTROL_DB": CONTROL,
           "NEXUS_RESTORE_USER": "inventory_observer", "NEXUS_RESTORE_PASSWORD": "unused-by-cleanup"}
    env.pop("DOCKER_CONTEXT", None)

    def output(*args):
        return subprocess.check_output([*docker, *args], env=env, stderr=subprocess.DEVNULL,
                                       text=True, timeout=15).strip()

    output("image", "inspect", "--format", "{{.Id}}", "postgres:17-alpine")
    if delayed_sms:
        result = delayed_sms_restore(docker, env, output, ops, delayed_sms == "previous")
        require(hashlib.sha256((ops / "restore.sh").read_bytes()).hexdigest() == restore_digest and
                hashlib.sha256(migration_path.read_bytes()).hexdigest() == migration_digest,
                "Operator assets changed during the delayed-tenant run")
        return {"status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(), "mode": delayed_sms,
                "restore_script_sha256": restore_digest, "sms_quota_migration_sha256": migration_digest, **result}
    cases = {}
    for fault in (None, "missing_database", "missing_flow_table", "missing_passkey_table",
                  "missing_sms_usage", "malformed_sms_usage", "partial_sms_index",
                  "malformed_canonical_trigger", "malformed_canonical_hold",
                  "tagged_missing_membership_table", "invalid_registry_status",
                  "email_review_account_conflict", "email_review_address_conflict"):
        with isolated_restore(docker, env, ops, snapshot(fault)) as (project, status, restore_log):
            require(project, "Restore did not allocate a dedicated recovery project")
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
                    "missing_passkey_table": 'relation "nexus.auth_passkeys" does not exist',
                    "missing_sms_usage": 'relation "nexus.auth_phone_usage" does not exist',
                    "malformed_sms_usage": "The restored project has an invalid SMS usage table",
                    "partial_sms_index": "The restored project has an invalid SMS usage table",
                    "malformed_canonical_trigger": "Invalid canonical SMS quota trigger on the project ledger",
                    "malformed_canonical_hold": "Invalid canonical SMS quota hold on the project ledger",
                    "tagged_missing_membership_table": "missing its account role table",
                    "invalid_registry_status": "restored project registry contains an invalid entry",
                    "email_review_account_conflict": "The restored accounts have conflicting email bindings",
                    "email_review_address_conflict": "The restored accounts have conflicting email bindings",
                }[fault]
                require(expected_error in restore_log, f"Restore stopped for an unexpected reason on {fault}")
                if fault.startswith("email_review_"):
                    require("@example.test" not in restore_log, "Rejected restore disclosed a historical address")
                cases[fault] = {"restore_exit": status, "database_state": state}
                continue
            require(status == 0 and state == "running", "Valid mixed-inventory restore failed")
            counts = ", ".join(f"(SELECT count(*) FROM nexus.{table})" for table in TRANSIENT)
            observed = {}
            observed_roles = {}
            observed_email = {}
            observed_passkeys = {}
            observed_sms = {}
            seeded_passkeys = {key: [account, {"fixture_count": count}] for key, account, count in ENROLLMENTS}
            for project_id, label, expected in ((ACTIVE, "active", 0), (ARCHIVED, "archived", 0),
                                                (LEGACY, "legacy_pre_membership", 0),
                                                (UNREGISTERED, "outside_registry", 1),
                                                (PROVISIONING, "allocated_provisioning", 1)):
                query = partial(tenant_query, output, project, project_id)

                values = query(f"SELECT json_build_array({counts}, {DURABLE})")
                require(values[:len(TRANSIENT)] == [expected] * len(TRANSIENT), f"{label} transient state differs")
                require(all(v is True for v in values[len(TRANSIENT):]), f"{label} durable state differs")
                observed[label] = dict(zip(TRANSIENT, values[:len(TRANSIENT)]))
                observed_roles[label] = role_state(query, project_id)
                observed_email[label] = email_state(query, project_id)
                enrollments = query("""SELECT coalesce(jsonb_object_agg(encode(id,'hex'),
                                        jsonb_build_array(user_id,credential)),'{}') FROM nexus.auth_passkeys""")
                expected_enrollments = seeded_passkeys if project_id in OUTSIDE else {}
                require(enrollments == expected_enrollments, f"{label} enrolled passkeys differ")
                observed_passkeys[label] = len(enrollments)
                observed_sms[label] = sms_state(query, project_id)
            require(len({state["cutoff"] for state in observed_sms.values() if "cutoff" in state}) == 1,
                    "Restored tenants received different SMS cutoffs")
            cases["mixed_inventory"] = {"transient_rows": observed, "durable_markers_preserved_per_database": 2,
                                        "role_inventory": observed_roles, "email_inventory": observed_email,
                                        "enrolled_passkeys": observed_passkeys, "sms_inventory": observed_sms,
                                        "default_service_keys": key_state(output, project, []),
                                        "unallocated_provisioning_accepted": True, "published_ports": 0}
    cases.update(verify_key_inputs(docker, env, output, ops))
    require(hashlib.sha256((ops / "restore.sh").read_bytes()).hexdigest() == restore_digest,
            "Restore script changed during the inventory run")
    require(hashlib.sha256(migration_path.read_bytes()).hexdigest() == migration_digest,
            "Quota migration changed during the inventory run")
    return {"status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
            "restore_script_sha256": restore_digest, "sms_quota_migration_sha256": migration_digest,
            "fixture": "trusted synthetic SQL using repository control, project and identity migrations",
            "control_database": CONTROL, "cases": cases}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ops-dir", type=Path, default=ROOT / "ops")
    parser.add_argument("--delayed-sms", choices=("previous", "current"),
                        help="Exercise a late first-time tenant install with a controlled previous-hour cutoff.")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = json.dumps(run(args.ops_dir.resolve(), args.delayed_sms), indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(result)
    print(result, end="")
