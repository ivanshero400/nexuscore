#!/usr/bin/env python3
"""Exercise identity recovery on private local networks using cached postgres:17-alpine and alpine:3.23 images."""

import argparse
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode

from recovery import CLIENT, Client, ROOT, approved_source_keys, cmd, restore_environment
from recovery_trust import require
from run_database_recovery import remove_database
from run_queue_recovery import executable, interrupt, local_docker, wait_database


# A nondefault catalog name also exercises literal database selection during restore.
CONTROL_DB = "nexus_sessions=drill"
SCHEMA = {"resources": [{"name": "notes", "owner_field": "owner", "fields": [
    {"name": "owner", "type": "uuid", "required": True, "private": True},
    {"name": "text", "type": "text", "required": True}]}]}


def await_http(api):
    for _ in range(80):
        try:
            if api.raw("GET", "/healthz")[0] == 200:
                return
        except subprocess.CalledProcessError:
            pass
        time.sleep(0.25)
    raise AssertionError("Private API did not become ready")


def dev_link(api, project, email, purpose):
    # The private mailbox is tmpfs inside the disposable API container.
    mail = cmd(["docker", "exec", api.container, "sh", "-ec", "cat /run/mail/identity-*.json"])
    found = [msg["token"] for line in mail.stdout.splitlines() if (msg := json.loads(line)) and
             (msg["to"], msg["project"], msg["purpose"]) == (email, project, purpose)]
    require(len(found) == 1, "Expected one delivered challenge for this account and purpose")
    return found[0]


def confirm_recovery_email(recovered, project_id, user_id, email, *, expected=True):
    """Pass the current authority's email to the operator tool only through stdin."""
    result = subprocess.run([sys.executable, "-I", recovered.ops / "confirm-recovery-email.py",
                             recovered.recovery_project, project_id, user_id],
                            env={**os.environ, "NEXUS_RESTORE_CONTROL_DB": recovered.control_db,
                                 "NEXUS_RECOVERY_DB_USER": "postgres"},
                            input=email + "\n", capture_output=True, text=True, timeout=45)
    require((result.returncode == 0) == expected, "Unexpected restored email confirmation result")
    require(email not in result.stdout + result.stderr, "Restored email was disclosed by the operator tool")
    return result.returncode


def reset_recovered_login(recovered, project_id, profile):
    auth = "/v1/projects/" + project_id + "/auth/"
    email = profile["email"]
    accepted = recovered.call("POST", auth + "recover", data={"email": email})
    require(accepted == {"accepted": True}, "Confirmed account could not request password recovery")
    new_password = secrets.token_urlsafe(24)
    result = recovered.call("POST", auth + "verify", data={"token": dev_link(recovered, project_id, email, "recover"),
                                                            "password": new_password})
    require(result["user"] == profile, "Re-enrollment changed the verified account")
    return recovered.call("POST", auth + "login", data={"email": email, "password": new_password})


def new_tenant(api, admin, label):
    project = api.call("POST", "/v1/projects", admin, {"name": f"restore-{label}"})
    path = "/v1/projects/" + project["id"]
    auth = path + "/auth/"
    editor = project["key"]
    api.call("POST", path + "/schema", editor, {"base_version": 0, "spec": SCHEMA})
    api.call("POST", path + "/freeze", editor, {})
    schema = api.call("GET", path + "/schema", editor)
    require(schema["mode"] == "production", "Expected a frozen project")
    credentials = {"email": label + "@example.test", "password": secrets.token_urlsafe(24)}
    accepted = api.call("POST", auth + "register", data=credentials)
    require(accepted == {"accepted": True}, "Registration was refused")
    verify = {"token": dev_link(api, project["id"], credentials["email"], "register"),
              "password": credentials["password"]}
    session = api.call("POST", auth + "verify", data=verify)
    token = session["access_token"]
    row = api.call("POST", path + "/data/notes", token, {"text": "private-" + label})
    api.call("POST", auth + "magic", data={"email": credentials["email"]})
    return {"path": path, "auth": auth, "id": project["id"], "editor": editor, "schema": schema,
            "credentials": credentials, "profile": session["user"], "token": token, "row": row,
            "record": path + "/data/notes/" + row["id"],
            "magic": dev_link(api, project["id"], credentials["email"], "magic")}


def views(api, who, token, status):
    for path, expected in ((who["auth"] + "me", who["profile"]), (who["record"], who["row"])):
        body = api.call("GET", path, token, expected=status)
        if status == 200:
            require(body == expected, "Unexpected identity or private row")
        else:
            require(body.get("error", {}).get("code") == "invalid_credentials", "Unexpected denial code")
    return {"profile_http": status, "owner_record_http": status}


def verify_link(api, who, status):
    result = api.call("POST", who["auth"] + "verify", data={"token": who["magic"]}, expected=status)
    if status == 401:
        require(result.get("error", {}).get("code") == "invalid_credentials", "Unexpected magic link denial")
        return None
    require(result["user"] == who["profile"], "A verified link changed the user identity")
    return result["access_token"]



def restore_failure(log, returncode):
    # A dump can contain secrets. Classify stderr locally without emitting SQL, names or raw output.
    messages = log.read_bytes().lower()
    classifications = {
        "disk exhausted": [b"no space left", b"disk quota exceeded"],
        "connection options": [b"invalid connection option", b"invalid connection string", b'invalid uri',
                               b'missing "="', b'unrecognized connection parameter'],
        "database connection": [b"could not connect", b"connection to server", b"connection refused"],
        "invalid database reconnect": [b"\\connect:", b"invalid command \\connect"],
        "authentication": [b"authentication failed", b"no pg_hba.conf entry"],
        "database or relation missing": [b"does not exist"],
        "duplicate object": [b"already exists", b"duplicate key"],
        "SQL syntax": [b"syntax error"],
        "Docker network": [b"address pools", b"pool overlaps"],
        "Docker service": [b"error response from daemon", b"failed to create"],
        "PostgreSQL grant origin": [b"grantor", b"as grantor"],
        "PostgreSQL error": [b"error:", b"fatal:"],
    }
    classes = [name for name, signatures in classifications.items() if any(s in messages for s in signatures)]
    return f"Private restore exited {returncode} ({', '.join(classes) or 'unclassified error'})"


def run_private_restore(core, ops, go, scenario, source_core=None, *, passkey_origin=None,
                        sms_gateway=False, live_upgrade=False, peer_timezones=None, release_public_key=None):
    """Run private HTTP clients on an isolated installation for logical recovery or an in-place upgrade."""
    local_docker()
    template = ops / "restore.compose.yaml"
    require(all((ops / n).is_file() for n in ("backup.sh", "restore.sh", template.name)),
            "Select the directory containing the backup and restore scripts and Compose file")
    started = datetime.now(timezone.utc).isoformat()
    suffix = secrets.token_hex(10)
    source = "nexus-session-restore-" + suffix
    password, admin = secrets.token_hex(32), secrets.token_hex(32)
    env = {**os.environ, "COMPOSE_PROJECT_NAME": source, "COMPOSE_FILE": str(template),
           "NEXUS_RESTORE_USER": "postgres", "NEXUS_RESTORE_PASSWORD": password,
           "NEXUS_DB_SERVICE": "db", "NEXUS_RESTORE_CONTROL_DB": CONTROL_DB}
    env.pop("NEXUS_RESTORE_KEY_INVENTORY", None)
    env.pop("NEXUS_RESTORE_HANDOFF_FILE", None)
    env.pop("NEXUS_BACKUP_USER", None)
    compose = ["docker", "compose", "-p", source, "-f", str(template)]
    cleanup_args = ["down", "--volumes"]
    with tempfile.TemporaryDirectory(prefix="nexus-session-restore-") as tmp, ExitStack() as cleanup:
        folder = Path(tmp)
        (folder / "client.go").write_text(CLIENT)
        cmd([go, "build", "-trimpath", "-o", folder / "client", folder / "client.go"],
            env={**os.environ, "GOOS": "linux", "CGO_ENABLED": "0", "GOPROXY": "off"})
        (folder / "client").chmod(0o555)
        binaries = {"source": source_core or core, "recovered": core}
        for label, binary in binaries.items():
            shutil.copyfile(binary, folder / label)
            (folder / label).chmod(0o555)
        # Ordinary recovery fixtures only need a public test vector to freeze projects.
        public = release_public_key.read_bytes() if release_public_key else base64.b64encode(bytes.fromhex(
            "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"))
        (folder / "trust").write_bytes(public)
        (folder / "trust").chmod(0o444)

        gateway = None
        if sms_gateway:
            from restore_sms_gateway import RestoreSmsGateway
            gateway = RestoreSmsGateway(folder, go)
        passkey_args = []

        def start_core(project, label, instance=None):
            network = project + "_isolated"
            require(cmd(["docker", "network", "inspect", "--format", "{{.Internal}}", network]).stdout.strip() == b"true",
                    "Expected an internal disposable network")
            name = "nexus-session-api-" + (instance or label) + "-" + suffix
            connection = {"sslmode": "disable"}
            if peer_timezones:
                connection.update(timezone=peer_timezones[label], application_name="sms_" + label)
            settings = {**env, "NEXUS_ADMIN_TOKEN": admin,
                        "NEXUS_DATABASE_URL": f"postgres://postgres:{password}@db:5432/{CONTROL_DB}?{urlencode(connection)}"}
            sms_args = []
            if gateway is not None:
                sms_args, sms_env = gateway.core_settings(network, cleanup)
                settings.update(sms_env)
            cidfile = folder / ((instance or label) + ".cid")
            cleanup.callback(remove_database, ["docker"], cidfile)
            cmd(["docker", "run", "--cidfile", str(cidfile), "--name", name, "--pull=never", "--network", network, "-d", "--read-only",
                 "--user", "65532:65532", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                 "--tmpfs", "/run/mail:rw,noexec,nosuid,nodev,size=1m,mode=0700,uid=65532,gid=65532",
                 "-v", str(folder / "client") + ":/run/test-client:ro", "-v", str(folder / label) + ":/run/nexus:ro",
                 "-v", str(folder / "trust") + ":/run/trust:ro", "-e", "NEXUS_ADMIN_TOKEN", "-e", "NEXUS_DATABASE_URL",
                 "-e", "NEXUS_LISTEN=127.0.0.1:8080", "-e", "NEXUS_AUTH_DEV_MAILBOX=/run/mail",
                 "-e", "NEXUS_RELEASE_PUBLIC_KEY_FILE=/run/trust", *passkey_args, *sms_args, "--entrypoint", "/run/nexus", "alpine:3.23"],
                env=settings)
            api = Client(name)
            api.database_container = project + "-db-1"
            if gateway is not None:
                api.sms_code = gateway.code
                api.sms_counts = lambda project_id: gateway.counts(network, project_id)
            await_http(api)
            return api

        cleanup.callback(cmd, compose + cleanup_args, env=env)
        cmd(compose + ["up", "-d", "--pull", "never", "db"], env=env)
        source_db = source + "-db-1"
        wait_database(["docker"], source_db)
        cmd(["docker", "exec", "--user", "postgres", source_db, "createdb", "-U", "postgres", CONTROL_DB])
        src = start_core(source, "source")
        if gateway is not None:
            def enable_sms(limits):
                gateway.configure(limits)
                cmd(["docker", "stop", src.container])
                src.container = start_core(source, "source", "source-sms").container

            src.enable_sms = enable_sms
        if passkey_origin is not None:
            # Browser credentials stay local. Projects have random IDs, so only
            # after provisioning can the initial source be replaced with its RP settings.
            require(passkey_origin == "https://localhost:9443", "Expected the private browser's HTTPS origin")

            def enable_passkeys(projects):
                require(not passkey_args and projects and all(re.fullmatch("[0-9a-f]{24}", p) for p in projects),
                        "Configure the private passkey projects once after provisioning")
                for project in projects:
                    passkey_args.extend(["-e", f"NEXUS_AUTH_{project.upper()}_PASSKEY_ORIGIN={passkey_origin}"])
                cmd(["docker", "stop", src.container])
                src.container = start_core(source, "source", "source-passkeys").container

            src.enable_passkeys = enable_passkeys
        dump = folder / "cluster.sql"

        def backup(api=None):
            # pg_dumpall snapshots the control and tenant databases separately. Quiesce the only writer.
            api = api or src
            target = dump if api is src else folder / ("recovery-branch-" + secrets.token_hex(8) + ".sql")
            project = source if api is src else api.recovery_project
            cmd(["docker", "stop", api.container])
            try:
                settings = {**env, "COMPOSE_PROJECT_NAME": project}
                if api is not src:
                    settings["NEXUS_BACKUP_USER"] = "postgres"
                cmd([ops / "backup.sh", target], env=settings)
                require(stat.S_IMODE(target.stat().st_mode) == 0o600, "Unexpected dump permissions")
            finally:
                cmd(["docker", "start", api.container])
                await_http(api)
            return target

        def restore(inventory=None, *, handoffs=None, expect_handoff_refusal=False, snapshot=None):
            nonlocal elapsed
            # The official script allocates its own recovery project, including on partial restore.
            # Read its name even on failure so that only that private volume can be cleaned up.
            log = folder / "restore.stderr"
            restore_start = time.monotonic()
            with log.open("wb") as stderr:
                try:
                    settings = restore_environment(env, folder, inventory)
                    if handoffs is not None:
                        with tempfile.NamedTemporaryFile(mode="w", dir=folder, encoding="utf-8", delete=False) as handoff:
                            json.dump(handoffs, handoff, allow_nan=False)
                        settings["NEXUS_RESTORE_HANDOFF_FILE"] = handoff.name
                    result = subprocess.run([ops / "restore.sh", snapshot or dump], cwd=ROOT, env=settings, stderr=stderr,
                                            stdout=subprocess.DEVNULL, timeout=180)
                finally:
                    match = re.search(rb"^Recovery project (nexus-restore-[a-f0-9]{24}),", log.read_bytes(), re.M)
                    if match:
                        restored = match[1].decode()
                        cleanup_restore = ["docker", "compose", "-p", restored, "-f", str(template), *cleanup_args]
                        cleanup.callback(cmd, cleanup_restore, env=env)
            if expect_handoff_refusal:
                require(match is not None and result.returncode != 0 and
                        b"Restored source does not match the supplied active handoff" in log.read_bytes(),
                        "Expected a handoff mismatch after replaying the snapshot. " + restore_failure(log, result.returncode))
                name = restored + "-db-1"
                state = cmd(["docker", "inspect", "--format", "{{.State.Status}}", name]).stdout.strip()
                bindings = cmd(["docker", "inspect", "--format", "{{json .HostConfig.PortBindings}}", name]).stdout
                require(state == b"exited" and not json.loads(bindings) and not cmd(["docker", "port", name]).stdout.strip(),
                        "Refused recovery must leave a stopped database with no configured published port")
                cmd(cleanup_restore, env=env)
                return {"database_state": "exited", "published_ports": 0}
            if match is None or result.returncode != 0:
                raise AssertionError(restore_failure(log, result.returncode))
            elapsed = round(time.monotonic() - restore_start, 3)
            recovered_db = restored + "-db-1"
            recovered = start_core(restored, "recovered")
            recovered.recovery_project = restored
            recovered.control_db = CONTROL_DB
            recovered.ops = ops
            for name in (source_db, src.container, recovered_db, recovered.container):
                require(not cmd(["docker", "port", name]).stdout.strip(), "Fixture unexpectedly published a port")
            return recovered

        builds = {"started_utc": started, "core_sha256": hashlib.sha256((folder / "recovered").read_bytes()).hexdigest(),
                  "source_core_sha256": hashlib.sha256((folder / "source").read_bytes()).hexdigest()}
        if live_upgrade or peer_timezones:
            if live_upgrade:
                require(source_core and builds["core_sha256"] != builds["source_core_sha256"],
                        "A mixed-version control requires two distinct core builds")

            def start_candidate():
                candidate = start_core(source, "recovered", "candidate")
                for name in (source_db, src.container, candidate.container):
                    require(not cmd(["docker", "port", name]).stdout.strip(), "Live upgrade exposed a fixture port")
                return candidate

            details = scenario(src, admin, start_candidate)
            return {**builds, "published_ports": 0, **details}
        elapsed = None
        details = scenario(src, admin, backup, restore)
        require(elapsed is not None, "Expected the scenario to recover the backup")
        quota_migration = ops / "smsquota" / "migration.sql"
        if quota_migration.is_file():
            builds["sms_quota_migration_sha256"] = hashlib.sha256(quota_migration.read_bytes()).hexdigest()
        return {**builds, "restore_script_sha256": hashlib.sha256((ops / "restore.sh").read_bytes()).hexdigest(),
                "cluster_dump_bytes": dump.stat().st_size, "restore_elapsed_seconds": elapsed,
                "published_ports": 0, **details}


def run(core, ops, go, baseline):
    def scenario(src, admin, backup, restore):
        a, b = [new_tenant(src, admin, label) for label in ("a", "b")]
        for tenant in (a, b):
            views(src, tenant, tenant["token"], 200)
        src.call("PATCH", b["path"], admin, {"status": "archived"})
        backup()
        src.call("PATCH", b["path"], admin, {"status": "active"})
        require(src.call("POST", a["auth"] + "logout", a["token"], {}) == {"revoked": True}, "Logout failed")
        from_link = verify_link(src, a, 200)
        verify_link(src, a, 401)
        live_before = {"a_logged_out": views(src, a, a["token"], 401),
                       "a_new_session": views(src, a, from_link, 200), "b_active": views(src, b, b["token"], 200)}

        inventory = []
        for tenant in (a, b):
            inventory.extend(approved_source_keys(src, tenant["path"], tenant["editor"], "editor"))
        recovered = restore(inventory)
        require({p["id"]: p["status"] for p in recovered.call("GET", "/v1/projects", admin)} ==
                {a["id"]: "active", b["id"]: "archived"}, "Project states did not match the snapshot")
        recovered.call("PATCH", b["path"], admin, {"status": "active"})
        expected = 200 if baseline else 401
        historical = {}
        for label, tenant, other in (("a", a, b), ("b", b, a)):
            require(recovered.call("GET", tenant["path"] + "/schema", tenant["editor"]) == tenant["schema"],
                    "Frozen definition changed during recovery")
            old_views = views(recovered, tenant, tenant["token"], expected)
            recovered_magic_session = verify_link(recovered, tenant, expected)
            if recovered_magic_session:
                views(recovered, tenant, recovered_magic_session, 200)
            confirmed = (recovered.ops / "confirm-recovery-email.py").is_file()
            if confirmed:
                source_token = from_link if tenant is a else tenant["token"]
                current = src.call("GET", tenant["auth"] + "me", source_token)
                require(current == tenant["profile"], "Source account authority changed unexpectedly")
                recovered.call("POST", tenant["auth"] + "login", data=tenant["credentials"], expected=401)
                confirm_recovery_email(recovered, tenant["id"], current["id"], current["email"])
                fresh = reset_recovered_login(recovered, tenant["id"], current)
            else:
                fresh = recovered.call("POST", tenant["auth"] + "login", data=tenant["credentials"])
            require(fresh["user"] == tenant["profile"], "Password login did not recover the original account")
            fresh_token = fresh["access_token"]
            historical[label] = {"snapshot_session": old_views, "snapshot_magic_link_http": expected,
                                 "fresh_password_after_current_mailbox_confirmation": confirmed,
                                 "fresh_password_session": views(recovered, tenant, fresh_token, 200),
                                 "other_project": views(recovered, other, fresh_token, 401),
                                 "restored_session_at_original": views(src, tenant, fresh_token, 401)}
        live_after = {"a_logged_out": views(src, a, a["token"], 401), "a_new_session": views(src, a, from_link, 200),
                      "b_active": views(src, b, b["token"], 200)}
        require(live_before == live_after, "Original cluster identity state changed during restore")
        views(src, b, verify_link(src, b, 200), 200)
        return {"result": "passed", "mode": "baseline" if baseline else "acceptance",
                "frozen_projects": 2, "archived_project_restored_and_reactivated": True,
                "source_after_backup_and_logout": live_before, "restored": historical, "source_final": live_after,
                "source_a_spent_magic_link_replay_http": 401, "source_b_pending_magic_link_final_http": 200,
                "definitions_preserved": True}

    return run_private_restore(core, ops, go, scenario)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True, help="Native Linux core executable for this machine")
    parser.add_argument("--ops-dir", type=Path, default=ROOT / "ops", help="Directory of trusted backup and restore scripts")
    parser.add_argument("--go", default="go", help="Go compiler for the private HTTP client")
    parser.add_argument("--baseline", action="store_true", help="Assert the historical pre-invalidation restore behavior")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = json.dumps(run(args.core, args.ops_dir.resolve(), args.go, args.baseline), indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
