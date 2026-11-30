"""Local physical PostgreSQL standby for the disposable private_database_core fixture."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import ipaddress
from pathlib import Path
import re
import secrets
import signal
import subprocess
import tempfile
import threading
import time

from run_database_recovery import loopback_port, remove_database
from run_queue_recovery import FixtureError, interrupt, local_docker


def command(docker, args, *, data=None, timeout=12, check=True):
    result = subprocess.run([*docker, *args], input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, timeout=timeout)
    if check and result.returncode:
        # SQL, passwords and process environments never enter an error message.
        raise FixtureError(f"PostgreSQL standby fixture failed during Docker {args[0]}")
    return result


def sql(docker, container, statements, *, check=True, timeout=12):
    result = command(docker, ["exec", "-i", "--user", "postgres", container,
                              "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "postgres"],
                     data=statements + "\n", timeout=timeout, check=check)
    return result.stdout.strip() if result.returncode == 0 else None


def wait_until(condition, label, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.15)
    raise FixtureError(f"Timed out waiting for {label}")


def bridge_ip(docker, container):
    raw = command(docker, ["inspect", "--format",
                           '{{with index .NetworkSettings.Networks "bridge"}}{{.IPAddress}}{{end}}', container]).stdout.strip()
    return str(ipaddress.IPv4Address(raw))


@dataclass(frozen=True)
class Standby:
    docker: list
    primary: str
    container: str
    port: int
    application_name: str
    role: str
    primary_ip: str
    standby_ip: str

    def _sender(self):
        # All interpolated identifiers and IP addresses are generated or validated by the fixture.
        return sql(self.docker, self.primary, f"""
            SELECT application_name, current_setting('synchronous_commit'), sync_state
            FROM pg_stat_replication
            WHERE application_name='{self.application_name}' AND usename='{self.role}'
              AND client_addr='{self.standby_ip}'::inet AND state='streaming';
        """, check=False)

    def _receiving(self):
        return sql(self.docker, self.container, f"""
            SELECT pg_is_in_recovery() AND EXISTS (
                SELECT 1 FROM pg_stat_wal_receiver
                WHERE status='streaming' AND sender_host='{self.primary_ip}' AND sender_port=5432);
        """, check=False) == "t"

    def wait_replayed(self):
        lsn = sql(self.docker, self.primary, "SELECT pg_current_wal_lsn();")
        if not re.fullmatch(r"[0-9A-F]+/[0-9A-F]+", lsn or ""):
            raise FixtureError("Invalid primary WAL position")

        def caught_up():
            return sql(self.docker, self.container, f"""
                SELECT pg_is_in_recovery() AND pg_last_wal_replay_lsn() >= '{lsn}'::pg_lsn;
            """, check=False) == "t"

        wait_until(caught_up, "the standby to replay the captured WAL position")
        return lsn

    def _sync_settings(self):
        observed = self._sender()
        if not observed:
            return None
        name, mode, state = observed.split("|")
        if mode == "remote_apply" and state == "sync":
            return {"application_name": name, "synchronous_commit": mode, "sync_state": state}
        return None

    def sync_apply_active(self):
        return bool(self._sync_settings())

    def enable_sync_apply(self):
        # These file-backed settings are changed only after pg_basebackup has finished.
        sql(self.docker, self.primary, f"""
            ALTER SYSTEM SET synchronous_standby_names = '{self.application_name}';
            ALTER SYSTEM SET synchronous_commit = 'remote_apply';
            SELECT pg_reload_conf();
        """)
        return wait_until(self._sync_settings, "synchronous remote_apply acknowledgement")

    def promote(self):
        stopped = command(self.docker, ["inspect", "--format", "{{.State.Status}} {{.State.ExitCode}}",
                                        self.primary]).stdout.strip()
        if stopped != "exited 137":
            raise FixtureError("Promotion requires the fixture primary to be stopped by SIGKILL")
        if sql(self.docker, self.container, "SELECT pg_is_in_recovery();") != "t":
            raise FixtureError("Expected a recovering standby before promotion")
        if sql(self.docker, self.container, "SELECT pg_promote(true, 30);", timeout=35) != "t":
            raise FixtureError("The physical standby did not promote")
        if sql(self.docker, self.container, "SELECT pg_is_in_recovery(), current_setting('transaction_read_only');") != "f|off":
            raise FixtureError("Promoted PostgreSQL is not writable")
        sql(self.docker, self.container, """
            BEGIN;
            CREATE TEMP TABLE nexus_writable_probe (value integer);
            INSERT INTO nexus_writable_probe VALUES(1);
            COMMIT;
        """)


def remove_standby(docker, cidfile, name, owner):
    if not cidfile.exists() or not cidfile.read_text().strip():
        # A cancelled Docker create may allocate the container before writing --cidfile.
        # Verify both its generated name and its per-invocation ownership label.
        deadline = time.monotonic() + 2
        while True:
            result = command(docker, ["inspect", "--type", "container", "--format",
                             '{{.Id}} {{index .Config.Labels "io.nexuscore.standby-owner"}}', name], check=False)
            if result.returncode == 0:
                cid, _, label = result.stdout.strip().partition(" ")
                if label != owner or not re.fullmatch(r"[0-9a-f]{64}", cid):
                    return
                cidfile.write_text(cid)
                break
            if time.monotonic() >= deadline:
                return
            time.sleep(0.15)
    remove_database(docker, cidfile)


def clean_primary(docker, primary, name, role):
    running = command(docker, ["inspect", "--format", "{{.State.Running}}", primary], check=False)
    if running.stdout.strip() != "true":
        # The outer disposable fixture owns this stopped primary and its data volume.
        return
    # Revert before stopping the standby so cleanup cannot strand a waiting transaction.
    sql(docker, primary, """
        SET synchronous_commit = 'local';
        ALTER SYSTEM RESET synchronous_standby_names;
        ALTER SYSTEM RESET synchronous_commit;
        SELECT pg_reload_conf();
    """)
    command(docker, ["exec", "--user", "postgres", primary, "sh", "-ec",
                     'sed -i "/# $1$/d" "$PGDATA/pg_hba.conf"', "sh", name])
    sql(docker, primary, f"SET synchronous_commit='local';\nDROP ROLE IF EXISTS {role};\nSELECT pg_reload_conf();")


@contextmanager
def standby(fixture):
    """Clone only the owned local primary and yield a bounded manual failover fixture."""
    docker = local_docker()
    primary = fixture.container
    if not re.fullmatch(r"[0-9a-f]{64}", primary):
        raise FixtureError("A private_database_core container ID is required")
    tag = secrets.token_hex(8)
    name = "nexus_standby_" + tag
    role = "nx_repl_" + tag
    password = secrets.token_hex(32)
    port = loopback_port()
    with tempfile.TemporaryDirectory(prefix="nexus-standby-") as tmp, ExitStack() as cleanup:
        if threading.current_thread() is threading.main_thread() and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL:
            previous = signal.signal(signal.SIGTERM, interrupt)
            cleanup.callback(signal.signal, signal.SIGTERM, previous)
        primary_name = command(docker, ["inspect", "--format", "{{.Name}}", primary]).stdout.strip()
        if not re.fullmatch(r"/nexus-db-recovery-[0-9a-f]{16}", primary_name):
            raise FixtureError("Refusing to configure an unrelated PostgreSQL container")
        cidfile = Path(tmp) / "standby.cid"
        owner = secrets.token_hex(16)
        cleanup.callback(remove_standby, docker, cidfile, name, owner)
        # Keep the clone offline while pg_basebackup populates its own anonymous volume.
        script = """
            chown postgres:postgres "$PGDATA"
            chmod 0700 "$PGDATA"
            touch /tmp/nexus-volume-ready
            while [ ! -f /tmp/nexus-clone-ready ]; do sleep 0.1; done
            exec docker-entrypoint.sh postgres
        """
        command(docker, ["create", "--pull=never", "--cidfile", str(cidfile), "--name", name,
                         "--label", f"io.nexuscore.standby-owner={owner}", "--restart=no", "--network", "bridge", "--publish", f"127.0.0.1:{port}:5432",
                         "--mount", "type=volume,destination=/var/lib/postgresql/data,volume-nocopy",
                         "postgres:17-alpine", "sh", "-ec", script])
        cid = cidfile.read_text().strip()
        command(docker, ["start", cid])
        wait_until(lambda: command(docker, ["exec", cid, "test", "-f", "/tmp/nexus-volume-ready"],
                                    check=False).returncode == 0, "standby data directory")
        if command(docker, ["port", cid, "5432/tcp"]).stdout.strip() != f"127.0.0.1:{port}":
            raise FixtureError("Standby port was not bound to the expected loopback address")
        primary_ip, replica_ip = bridge_ip(docker, primary), bridge_ip(docker, cid)
        replica = Standby(docker, primary, cid, port, name, role, primary_ip, replica_ip)
        cleanup.callback(clean_primary, docker, primary, name, role)
        sql(docker, primary, f"SET password_encryption='scram-sha-256';\n"
                             f"CREATE ROLE {role} LOGIN REPLICATION PASSWORD '{password}';")
        command(docker, ["exec", "-i", "--user", "postgres", primary, "sh", "-ec", 'cat >> "$PGDATA/pg_hba.conf"'],
                data=f"\nhost replication {role} {replica_ip}/32 scram-sha-256 # {name}\n")
        sql(docker, primary, "SELECT pg_reload_conf();")
        passfile = "/tmp/nexus-standby.pgpass"
        command(docker, ["exec", "-i", "--user", "postgres", cid, "sh", "-ec",
                         'umask 077; cat > "$1"', "sh", passfile],
                data=f"{primary_ip}:5432:replication:{role}:{password}\n")
        conninfo = f"host={primary_ip} port=5432 user={role} application_name={name} passfile={passfile}"
        command(docker, ["exec", "--user", "postgres", cid, "pg_basebackup", "-D", "/var/lib/postgresql/data",
                         "--dbname", conninfo, "--write-recovery-conf", "--wal-method=stream",
                         "--checkpoint=fast", "--no-password"], timeout=120)
        command(docker, ["exec", cid, "touch", "/tmp/nexus-clone-ready"])
        wait_until(lambda: replica._receiving() and replica._sender(), "a streaming physical standby")
        identifier = "SELECT system_identifier FROM pg_control_system();"
        if sql(docker, primary, identifier) != sql(docker, cid, identifier):
            raise FixtureError("Standby and primary system identifiers differ")
        replica.wait_replayed()
        yield replica
