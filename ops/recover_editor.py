"""Issue one replacement project editor on a completed, isolated logical restore."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys


class RecoveryError(Exception):
    pass


def output(args, sql=None):
    result = subprocess.run(args, input=sql or "", text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=20)
    if result.returncode:
        raise RecoveryError("Could not verify the local recovery environment or database operation.")
    return result.stdout.strip()


def verify_network(docker, network_id, network_name, database_id):
    # This verifies the current Docker topology. Operators must fence traffic and
    # keep the topology stable for the entire recovery and cutover.
    description = '{{.Name}}|{{.Internal}}|{{range $id, $_ := .Containers}}{{$id}} {{end}}'
    info = output([*docker, "network", "inspect", "--format", description, network_id]).split("|")
    if len(info) != 3 or info[:2] != [network_name, "true"]:
        raise RecoveryError("Expected the dedicated internal recovery network.")
    members = info[2].split()
    if database_id not in members or not all(re.fullmatch("[0-9a-f]{64}", member) for member in members):
        raise RecoveryError("Could not verify the recovery network membership.")
    fields = ["{{.Id}}", "{{len .HostConfig.PortBindings}}", "{{.HostConfig.PublishAllPorts}}",
              "{{range .NetworkSettings.Ports}}{{if .}}published{{end}}{{end}}",
              "{{range .NetworkSettings.Networks}}{{.NetworkID}} {{end}}"]
    peers = output([*docker, "inspect", "--type", "container", "--format", "|".join(fields), *members])
    checked = set()
    for row in peers.splitlines():
        peer = row.rstrip().split("|")
        if len(peer) != len(fields) or peer[1:] != ["0", "false", "", network_id]:
            raise RecoveryError("Every recovery peer must use only its internal network and have no published ports.")
        checked.add(peer[0])
    if checked != set(members):
        raise RecoveryError("Could not verify every recovery network peer.")


def database_command(project):
    endpoint = os.environ.get("DOCKER_HOST")
    if os.environ.get("DOCKER_CONTEXT") or not endpoint:
        endpoint = output(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"])
    if not endpoint.startswith("unix:///"):
        raise RecoveryError("Select a local Unix Docker socket.")
    docker = ["docker", "--host", endpoint]
    network = project + "_isolated"
    fields = [
        "{{.Id}}", '{{index .Config.Labels "com.docker.compose.project"}}',
        '{{index .Config.Labels "com.docker.compose.service"}}', "{{.State.Running}}",
        '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}',
        "{{range .NetworkSettings.Networks}}{{.NetworkID}} {{end}}",
    ]
    info = output([*docker, "inspect", "--type", "container", "--format", "|".join(fields),
                   project + "-db-1"]).split("|")
    if (len(info) != len(fields) or info[1:5] != [project, "db", "true", project + "_pgdata"]
            or not re.fullmatch("[0-9a-f]{64}", info[0]) or not re.fullmatch("[0-9a-f]{64}", info[5])):
        raise RecoveryError("Expected the running recovery database on its private volume and one network.")
    verify_network(docker, info[5], network, info[0])
    # Use the immutable container ID and a socket connection. PGDATABASE provides
    # a literal libpq default even when the configured database name contains '='.
    database = os.environ.get("NEXUS_RESTORE_CONTROL_DB") or "nexus"
    user = os.environ.get("NEXUS_RECOVERY_DB_USER") or "postgres"
    return [*docker, "exec", "-i", "--user", "postgres", "-e", "PGDATABASE=" + database,
            "-e", "PGOPTIONS=-csearch_path=pg_catalog", info[0], "psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-h", "/var/run/postgresql", "-U", user]


def read_receipt(directory, filename, generation, project_id):
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as source:
        attrs = os.fstat(fd)
        if (not stat.S_ISREG(attrs.st_mode) or stat.S_IMODE(attrs.st_mode) != 0o600
                or attrs.st_uid != os.geteuid() or attrs.st_size > 4096):
            raise RecoveryError("Existing file must be an owner-only 0600 recovery credential.")
        try:
            value = json.loads(source.read(4097))
        except (ValueError, RecursionError):
            value = None
    if not (isinstance(value, dict) and value.keys() == {"version", "generation", "project_id", "id", "role", "key"}
            and type(value["version"]) is int and value["version"] == 1 and value["generation"] == generation
            and value["project_id"] == project_id and value["role"] == "editor" and isinstance(value["id"], str)
            and re.fullmatch("[a-f0-9]{24}", value["id"]) and isinstance(value["key"], str)
            and re.fullmatch("[A-Za-z0-9_-]{43}", value["key"])):
        raise RecoveryError("Existing file is not a credential for this recovery generation and project.")
    return value


def persist(directory, filename, value):
    temporary = ".nexus-editor-" + secrets.token_hex(16) + ".tmp"
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as target:
            os.fchmod(fd, 0o600)
            json.dump(value, target)
            target.write("\n")
            target.flush()
            os.fsync(fd)
        # Publish only a complete, durable receipt. link fails if another issuer
        # already delivered a credential here, including at a symlink.
        os.link(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        os.fsync(directory)
    finally:
        os.unlink(temporary, dir_fd=directory)


def recovery_target(project, project_id):
    match = re.fullmatch("nexus-restore-([a-f0-9]{24})", project)
    if not match or not re.fullmatch("[a-f0-9]{24}", project_id):
        raise RecoveryError("Expected a dedicated restore project name and a lowercase 24-hex project ID.")
    generation = match.group(1)
    # All literal substitutions below are validated fixed-length hex or a local SHA-256 digest.
    # The temporary restore login is disabled only after every tenant has finished recovery.
    eligible = f"""SELECT p.id FROM nexus_control.projects p, nexus_control.key_recovery r
        WHERE p.id='{project_id}' AND p.status IN ('active','archived')
          AND r.singleton AND r.generation='{generation}'
          AND EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='recovery_{generation}' AND NOT rolcanlogin)"""
    return generation, eligible


def recover(project, project_id, path):
    generation, eligible = recovery_target(project, project_id)
    command = database_command(project)
    editor = f"SELECT FROM nexus_control.keys WHERE project='{project_id}' AND role='editor'"
    state = f"""SELECT CASE WHEN NOT EXISTS ({eligible}) THEN 'unavailable'
                      WHEN EXISTS ({editor}) THEN 'occupied' ELSE 'empty' END"""
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        attrs = os.fstat(directory)
        if attrs.st_uid != os.geteuid() or stat.S_IMODE(attrs.st_mode) & 0o022:
            raise RecoveryError("Use an output directory owned by you without group or other write access.")
        existing = read_receipt(directory, path.name, generation, project_id)
        if existing is None:
            if output(command, state + ";") != "empty":
                raise RecoveryError("Recovery is incomplete, the project is unavailable, or it already has an editor.")
            value = {"version": 1, "generation": generation, "project_id": project_id, "id": secrets.token_hex(12),
                     "role": "editor", "key": secrets.token_urlsafe(32)}
            try:
                persist(directory, path.name, value)
            except FileExistsError:
                raise RecoveryError("Another process created this file. Retry to verify its credential.") from None
        else:
            value = existing
    finally:
        os.close(directory)
    digest = hashlib.sha256(value["key"].encode("ascii")).hexdigest()
    key_id = value["id"]
    if existing is not None:
        confirmed = output(command, f"""SELECT EXISTS ({eligible}) AND EXISTS (
            {editor} AND id='{key_id}' AND digest=decode('{digest}','hex'));""")
        if confirmed != "t":
            raise RecoveryError("The existing file has no matching active editor here. Use a new path for a fresh issuance.")
        return "Verified the existing recovery credential."
    # Project rotation takes this row lock first. It serializes competing recovery
    # issuers and conflicts with the foreign-key lock from a normal key insert.
    # Recheck the editor inventory in a separate READ COMMITTED statement.
    status = output(command, f"""
        BEGIN ISOLATION LEVEL READ COMMITTED;
        SET LOCAL search_path TO pg_catalog;
        SET LOCAL lock_timeout TO '5s';
        SET LOCAL statement_timeout TO '10s';
        DO $lock$ BEGIN
            PERFORM id FROM nexus_control.projects WHERE id='{project_id}' FOR UPDATE;
        END; $lock$;
        WITH target AS ({eligible})
        INSERT INTO nexus_control.keys(id, project, digest, role)
          SELECT '{key_id}', target.id, decode('{digest}','hex'), 'editor' FROM target
          WHERE NOT EXISTS ({editor}) RETURNING 'issued';
        COMMIT;
    """)
    if status != "issued":
        raise RecoveryError("No editor issued. Verify the saved file and the project's current editor inventory.")
    return "Issued one replacement editor. Keep the saved credential private."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="ops/recover-editor.sh", description=__doc__)
    parser.add_argument("recovery_compose_project")
    parser.add_argument("project_id")
    parser.add_argument("new_secret_file", type=Path)
    args = parser.parse_args()
    try:
        print(recover(args.recovery_compose_project, args.project_id, args.new_secret_file))
    except RecoveryError as exc:
        sys.exit(str(exc))
    except (OSError, subprocess.SubprocessError):
        sys.exit("Could not finish the local recovery operation. Verify an existing delivery file by retrying the same path.")
