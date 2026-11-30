"""Named-point physical recovery using an off-primary verified base backup and sealed WAL."""

from contextlib import ExitStack, contextmanager
from pathlib import Path
import re
import secrets
import signal
import subprocess
import tempfile
import threading
import time

from postgres_standby import command, sql, wait_until
from run_database_recovery import loopback_port
from run_queue_recovery import FixtureError, interrupt, local_docker


def _data_volume(docker, cid):
    raw = command(docker, ["inspect", "--format",
                           '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Type}} {{.Name}}{{end}}{{end}}',
                           cid]).stdout.strip()
    kind, _, volume = raw.partition(" ")
    if kind != "volume" or not re.fullmatch(r"[a-f0-9]{64}", volume):
        raise FixtureError("The PITR fixture requires private anonymous PostgreSQL data volumes")
    return volume


def _dispose(docker, name, owner):
    # Also covers cancellation between docker create and recording its ID.
    deadline = time.monotonic() + 2
    while True:
        result = command(docker, ["inspect", "--type", "container", "--format",
                                  '{{.Id}} {{index .Config.Labels "io.nexuscore.pitr-owner"}}', name], check=False)
        if result.returncode == 0:
            cid, _, label = result.stdout.strip().partition(" ")
            if label == owner and re.fullmatch(r"[0-9a-f]{64}", cid):
                command(docker, ["rm", "--force", "--volumes", cid], timeout=25)
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.1)


class PhysicalPITR:
    def __init__(self, fixture, docker, directory, cleanup):
        self._primary = fixture.container
        self._docker = docker
        self._directory = directory
        self._cleanup = cleanup
        self._tag = secrets.token_hex(8)
        self._slot = "nx_pitr_" + self._tag
        self._point = None
        self._archive = None
        self._restored = False
        self._volumes = {_data_volume(docker, self._primary)}
        self.base_info = {}

    def _container(self, kind, arguments, script, *params):
        name = "nexus-pitr-" + kind + "-" + self._tag
        owner = secrets.token_hex(16)
        cidfile = self._directory / (kind + ".cid")
        self._cleanup.callback(_dispose, self._docker, name, owner)
        command(self._docker, ["create", "--pull=never", "--cidfile", str(cidfile), "--name", name,
                               "--label", "io.nexuscore.pitr-owner=" + owner, "--restart=no", "--init",
                               "--mount", "type=volume,destination=/var/lib/postgresql/data,volume-nocopy",
                               *arguments, "postgres:17-alpine", "sh", "-ec", script, "sh", *params])
        cid = cidfile.read_text().strip()
        volume = _data_volume(self._docker, cid)
        if volume in self._volumes:
            raise FixtureError("Expected a new independent PostgreSQL data volume")
        self._volumes.add(volume)
        command(self._docker, ["start", cid])
        return cid, volume

    def _exec(self, script, *args, check=True, timeout=15):
        return command(self._docker, ["exec", "--user", "postgres", self._store, "sh", "-ec", script, "sh", *args],
                       timeout=timeout, check=check)

    def _release_slot(self):
        running = command(self._docker, ["inspect", "--format", "{{.State.Running}}", self._primary], check=False)
        if running.stdout.strip() == "true":
            sql(self._docker, self._primary,
                f"SELECT pg_terminate_backend(active_pid) FROM pg_replication_slots WHERE slot_name='{self._slot}' AND active_pid IS NOT NULL;")
            def released():
                sql(self._docker, self._primary,
                    f"SELECT pg_drop_replication_slot(slot_name) FROM pg_replication_slots WHERE slot_name='{self._slot}' AND NOT active;",
                    check=False)
                return sql(self._docker, self._primary,
                           f"SELECT NOT EXISTS(SELECT 1 FROM pg_replication_slots WHERE slot_name='{self._slot}');",
                           check=False) == "t"
            wait_until(released, "PITR replication slot cleanup", timeout=10)

    def _prepare(self):
        started = time.monotonic()
        system_id = sql(self._docker, self._primary, "SELECT system_identifier FROM pg_control_system();")
        timeline = int(sql(self._docker, self._primary, "SELECT timeline_id FROM pg_control_checkpoint();"))
        version = int(sql(self._docker, self._primary, "SHOW server_version_num;"))
        if version // 10000 != 17 or not system_id.isdecimal():
            raise FixtureError("A local PostgreSQL 17 primary is required")
        self._store, self._backup_volume = self._container(
            "backup", ["--network", "container:" + self._primary],
            'chown postgres:postgres "$PGDATA"; chmod 0700 "$PGDATA"; touch /tmp/pitr-volume-ready; exec sleep infinity',
        )
        wait_until(lambda: self._exec("test -f /tmp/pitr-volume-ready", check=False).returncode == 0,
                   "off-primary backup storage")
        self._exec('umask 077; mkdir "$PGDATA/wal"')
        self._cleanup.callback(self._release_slot)
        sql(self._docker, self._primary, f"SELECT slot_name FROM pg_create_physical_replication_slot('{self._slot}',true);")
        # Share only the disposable primary's network namespace. Its local
        # replication transport is reachable without a password export or data mount.
        conn = "host=127.0.0.1 port=5432 user=postgres connect_timeout=5 application_name=" + self._slot
        command(self._docker, ["exec", "--detach", "--user", "postgres", self._store, "pg_receivewal",
                               "--no-password", "--no-loop", "--synchronous", "--slot=" + self._slot,
                               "--dbname=" + conn, "--directory=/var/lib/postgresql/data/wal"])
        wait_until(lambda: sql(self._docker, self._primary, f"""
            SELECT EXISTS(SELECT 1 FROM pg_stat_replication r JOIN pg_replication_slots s ON s.active_pid=r.pid
            WHERE r.application_name='{self._slot}' AND s.slot_name='{self._slot}' AND r.state='streaming');
        """, check=False) == "t", "off-primary WAL receiver")
        self._exec('umask 077; pg_basebackup --dbname="$1" --no-password --pgdata="$PGDATA/base" '
                   '--format=plain --wal-method=stream --checkpoint=fast --manifest-checksums=SHA256; '
                   'pg_verifybackup "$PGDATA/base"', conn, timeout=120)
        manifest = self._exec('sha256sum "$PGDATA/base/backup_manifest"').stdout.split()[0]
        self.base_info = {"system_identifier": system_id, "source_timeline": timeline, "postgres_version_num": version,
                          "pg_verifybackup": True, "manifest_sha256": manifest,
                          "base_backup_ms": round((time.monotonic() - started) * 1000, 3),
                          "backup_separate_volume": True, "wal_receiver": "pg_receivewal"}
        sql(self._docker, self._primary, "SELECT pg_switch_wal();")

    def mark(self):
        if self._point is not None:
            raise FixtureError("The fixture already created its restore point")
        name = "nx_target_" + self._tag
        lsn = sql(self._docker, self._primary, f"SELECT pg_create_restore_point('{name}');")
        if not re.fullmatch(r"[0-9A-F]+/[0-9A-F]+", lsn):
            raise FixtureError("Invalid restore-point position")
        self._point = {"name": name, "lsn": lsn}
        return dict(self._point)

    def seal(self):
        if self._point is None:
            raise FixtureError("Create the named point before sealing its WAL archive")
        if self._archive is not None:
            return dict(self._archive)
        tip, advanced = sql(self._docker, self._primary, f"""
            SELECT pg_current_wal_flush_lsn(), pg_current_wal_flush_lsn() > '{self._point["lsn"]}'::pg_lsn;
        """).split("|")
        if advanced != "t":
            raise FixtureError("The source did not flush any transactions beyond the target")
        segment = sql(self._docker, self._primary, "SELECT pg_walfile_name(pg_switch_wal());")
        if not re.fullmatch(r"[A-F0-9]{24}", segment):
            raise FixtureError("Invalid closed WAL segment")
        wait_until(lambda: self._exec('test -s "$PGDATA/wal/$1"', segment, check=False).returncode == 0,
                   "completed off-primary WAL segment")
        self._release_slot()
        # Copy complete segments only. The immutable recovery view cannot see
        # the receiver's unfinished .partial file or any new WAL from the source.
        output = self._exec('''
            umask 077
            mkdir "$PGDATA/sealed"
            for f in "$PGDATA"/wal/*; do
                n=${f##*/}
                if echo "$n" | grep -Eq '^[0-9A-F]{24}$'; then cp "$f" "$PGDATA/sealed/$n"; fi
            done
            cd "$PGDATA/sealed"
            test -s "$1"
            sha256sum * > "$PGDATA/archive.sha256"
            sha256sum -c "$PGDATA/archive.sha256" >/dev/null
            wc -l < "$PGDATA/archive.sha256"
            wc -c < "$1"
            sha256sum "$PGDATA/archive.sha256" | cut -d ' ' -f 1
        ''', segment, timeout=60).stdout.strip().splitlines()
        count, segment_bytes = int(output[0]), int(output[1])
        self._archive = {"last_segment": segment, "post_marker_flush_lsn": tip, "segment_count": count,
                         "segment_bytes": segment_bytes, "archived_bytes": segment_bytes * count,
                         "archive_manifest_sha256": output[2], "archive_complete": True}
        return dict(self._archive)

    def _restore_container(self, target, kind):
        if self._archive is None:
            raise FixtureError("Seal the off-primary archive before a recovery trial")
        stopped = command(self._docker, ["inspect", "--format", "{{.State.Status}}", self._primary]).stdout.strip()
        if stopped != "exited":
            raise FixtureError("The disposable primary must be stopped before restoring")
        port = loopback_port() if kind == "restore" else None
        network = ["--network", "bridge", "--publish", f"127.0.0.1:{port}:5432"] if port else ["--network", "none"]
        mount = "type=volume,source=" + self._backup_volume + ",destination=/backup,readonly,volume-nocopy"
        # PostgreSQL's recovery.signal and restore_command select archive
        # recovery. hot_standby=off keeps both trials closed to readers until promotion.
        cid, _ = self._container(kind, [*network, "--mount", mount], '''
            umask 077
            chown postgres:postgres "$PGDATA"; chmod 0700 "$PGDATA"
            test -z "$(ls -A "$PGDATA")"
            (cd /backup/sealed && sha256sum -c /backup/archive.sha256 >/dev/null)
            cp -a /backup/base/. "$PGDATA/"
            touch "$PGDATA/recovery.signal"; chown postgres:postgres "$PGDATA/recovery.signal"
            exec docker-entrypoint.sh postgres -c archive_mode=off -c hot_standby=off \
                -c "restore_command=test -f '/backup/sealed/%f' && cp '/backup/sealed/%f' '%p'" \
                -c "recovery_target_name=$1" -c "recovery_target_timeline=$2" -c recovery_target_action=promote
        ''', target, str(self.base_info["source_timeline"]))
        if port and command(self._docker, ["port", cid, "5432/tcp"]).stdout.strip() != f"127.0.0.1:{port}":
            raise FixtureError("The restored server is not confined to the expected loopback port")
        return cid, port

    def _logs(self, cid):
        # Raw logs may refer to private database contents. Extract public recovery
        # evidence in memory and keep the diagnostic text out of the report.
        result = subprocess.run([*self._docker, "logs", cid], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                check=True, text=True, timeout=10)
        return result.stdout

    def missing_target(self):
        name = "nx_absent_" + self._tag
        cid, _ = self._restore_container(name, "missing")
        result = command(self._docker, ["wait", cid], timeout=45)
        if result.stdout.strip() == "0":
            raise FixtureError("Recovery to an absent target was unexpectedly successful")
        logs = self._logs(cid)
        message = "recovery ended before configured recovery target was reached"
        if message not in logs or "selected new timeline ID" in logs:
            raise FixtureError("Missing-target recovery did not fail before promotion as expected")
        return {"target_name": name, "exit_code": int(result.stdout), "failure_evidence": message,
                "promoted": False, "separate_scratch_volume": True}

    def restore(self):
        if self._restored:
            raise FixtureError("This fixture has already promoted its restored copy")
        started = time.monotonic()
        target = self._point["name"] if self._point else ""
        cid, port = self._restore_container(target, "restore")

        def writable():
            if command(self._docker, ["inspect", "--format", "{{.State.Running}}", cid]).stdout.strip() != "true":
                raise FixtureError("The named-target recovery process exited unexpectedly")
            return sql(self._docker, cid, "SELECT pg_is_in_recovery(), current_setting('transaction_read_only');",
                       check=False) == "f|off"

        wait_until(writable, "named-point archive recovery and promotion", timeout=45)
        sql(self._docker, cid, "CHECKPOINT;")
        observed = sql(self._docker, cid, """
            SELECT system_identifier, timeline_id, pg_last_wal_replay_lsn() FROM pg_control_system(), pg_control_checkpoint();
        """).split("|")
        found = f'recovery stopping at restore point "{target}"' in self._logs(cid)
        if observed[0] != self.base_info["system_identifier"] or int(observed[1]) <= self.base_info["source_timeline"] or not found:
            raise FixtureError("The restored system ID, new timeline or target-specific stop evidence is invalid")
        if observed[2] != self._point["lsn"]:
            raise FixtureError("Recovery replay did not stop at the LSN of the requested restore point")
        self._restored = True
        return {"port": port, "container": cid, "system_identifier": observed[0],
                "source_timeline": self.base_info["source_timeline"], "restored_timeline": int(observed[1]),
                "target_name": target, "target_stop_confirmed": found, "replay_lsn": observed[2],
                "restore_ms": round((time.monotonic() - started) * 1000, 3), "writable": True,
                "fresh_volume": True, "source_stopped": True}


@contextmanager
def physical_pitr(fixture):
    """Back up the owned primary; yield mark/seal/missing_target/restore operations."""
    docker = local_docker()
    primary = fixture.container
    if not re.fullmatch(r"[a-f0-9]{64}", primary):
        raise FixtureError("A disposable private_database_core instance is required")
    name = command(docker, ["inspect", "--format", "{{.Name}}", primary]).stdout.strip()
    if not re.fullmatch(r"/nexus-db-recovery-[a-f0-9]{16}", name):
        raise FixtureError("Refusing to back up an unrelated database")
    with tempfile.TemporaryDirectory(prefix="nx-pitr-") as tmp, ExitStack() as cleanup:
        if threading.current_thread() is threading.main_thread() and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL:
            previous = signal.signal(signal.SIGTERM, interrupt)
            cleanup.callback(signal.signal, signal.SIGTERM, previous)
        recovery = PhysicalPITR(fixture, docker, Path(tmp), cleanup)
        recovery._prepare()
        yield recovery
