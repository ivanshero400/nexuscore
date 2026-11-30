#!/usr/bin/env python3
"""Exercise a PostgreSQL crash against a private local cluster and one native API process."""

import argparse
import base64
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

from local_client import Api, local_address
from restart import stop, wait_ready
from run_queue_recovery import FixtureError, executable, interrupt, local_docker, wait_database


@dataclass(frozen=True)
class PrivateDatabaseCore:
    base: str
    admin: str = field(repr=False)
    container: str
    process: subprocess.Popen
    crash: Callable[[], None]
    start_database: Callable[[], None]
    start_replica: Callable[[], tuple[str, subprocess.Popen]]
    _contains_credential: Callable[[str], bool] = field(repr=False)
    start_core_on_port: Callable[[int], tuple[str, subprocess.Popen]]
    start_passkey_replica: Callable[[list[str], str, Path], tuple[str, subprocess.Popen]]
    start_smtp_replica: Callable[[dict, str], tuple[str, subprocess.Popen]]
    start_oidc_replica: Callable[[dict], tuple[str, subprocess.Popen]]

    def serialize_report(self, report):
        if not isinstance(report, dict):
            raise FixtureError("The database recovery scenario must return a JSON object")
        result = json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        if self._contains_credential(result):
            raise FixtureError("The recovery report contains a fixture credential")
        return result


def loopback_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def remove_database(docker, cidfile):
    if cidfile.is_file():
        cid = cidfile.read_text().strip()
        if cid:
            # --volumes removes only the anonymous storage attached to this container.
            subprocess.run([*docker, "rm", "--force", "--volumes", cid], check=True, timeout=25,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@contextmanager
def private_database_core(core, *, mirror_env=None, cors_origin=None, provision_core=None, release_public_key=None, worker_binary=None):
    """Provide a fresh PostgreSQL container and private API replicas until context exit."""
    docker = local_docker()
    password = secrets.token_hex(32)
    admin = secrets.token_hex(32)
    credentials = [password, admin]
    if mirror_env is not None:
        required = {"NEXUS_S3_" + name for name in (
            "ENDPOINT", "REGION", "BUCKET", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "LOCAL_TEST")}
        if set(mirror_env) != required or mirror_env["NEXUS_S3_LOCAL_TEST"] != "true":
            raise ValueError("Expected the disposable local mirror configuration")
        local_address(mirror_env["NEXUS_S3_ENDPOINT"])
        credentials.extend([mirror_env["NEXUS_S3_ACCESS_KEY_ID"], mirror_env["NEXUS_S3_SECRET_ACCESS_KEY"]])
    db_port = loopback_port()
    with tempfile.TemporaryDirectory(prefix="nexus-db-recovery-") as tmp, ExitStack() as cleanup:
        cidfile = Path(tmp) / "postgres.cid"
        cleanup.callback(remove_database, docker, cidfile)
        try:
            subprocess.run(
                [*docker, "create", "--pull=never", "--cidfile", str(cidfile), "--restart=no",
                 "--name", "nexus-db-recovery-" + secrets.token_hex(8),
                 "--publish", f"127.0.0.1:{db_port}:5432",
                 "--mount", "type=volume,destination=/var/lib/postgresql/data,volume-nocopy",
                 "--env", "POSTGRES_DB=nexus", "--env", "POSTGRES_PASSWORD", "postgres:17-alpine"],
                env={**os.environ, "POSTGRES_PASSWORD":password}, check=True, timeout=45,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except subprocess.CalledProcessError as exc:
            raise FixtureError("Could not create a disposable DB from the local postgres:17-alpine image") from exc
        cid = cidfile.read_text().strip()

        def start_database():
            # Do not wait for pg_isready here; exercise measures time to API recovery.
            subprocess.run([*docker, "start", cid], check=True, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def crash():
            subprocess.run([*docker, "kill", "--signal=KILL", cid], check=True, timeout=20,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            status = subprocess.check_output([*docker, "wait", cid], text=True, timeout=20,
                                             stderr=subprocess.DEVNULL).strip()
            if status != "137":
                raise FixtureError("The disposable PostgreSQL container did not exit on SIGKILL")

        start_database()
        wait_database(docker, cid)
        bound = subprocess.check_output([*docker, "port", cid, "5432/tcp"], text=True, timeout=10).strip()
        if bound != f"127.0.0.1:{db_port}":
            raise FixtureError("The database port does not match the fixture's reserved loopback address")
        env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT") if k in os.environ}
        if worker_binary is not None:
            env["NEXUS_WORKER_BINARY"] = executable(worker_binary)
        if cors_origin is not None:
            local_address(cors_origin)
            env["NEXUS_CORS_ORIGINS"] = cors_origin
        if mirror_env is not None:
            env.update(mirror_env)
        if release_public_key is None:
            # Fixtures that only freeze projects use the RFC 8032 section 7.1 public key.
            trust = Path(tmp) / "fixture.pub"
            trust.write_bytes(base64.b64encode(bytes.fromhex(
                "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")))
        else:
            trust = Path(release_public_key).resolve(strict=True)
        env.update({
            "TMPDIR":tmp,
            "NEXUS_ADMIN_TOKEN":admin,
            "NEXUS_RELEASE_PUBLIC_KEY_FILE":str(trust),
        })

        def launch_core(port, extra_env, binary=core):
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("Specify a loopback PostgreSQL port from 1 to 65535")
            database_url = f"postgres://postgres:{password}@127.0.0.1:{port}/nexus?sslmode=disable"
            address = f"127.0.0.1:{loopback_port()}"
            base = f"http://{address}"
            process = subprocess.Popen(
                [binary], env={**env, **extra_env, "NEXUS_LISTEN":address, "NEXUS_DATABASE_URL":database_url}, cwd=tmp,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            cleanup.callback(stop, process)
            try:
                wait_ready(process, base)
            except BaseException:
                stop(process)
                raise
            return base, process

        def start_core_on_port(port):
            return launch_core(port, {})

        def start_passkey_replica(project_ids, origin, mailbox):
            app = urlsplit(origin)
            if (app.scheme != "https" or app.hostname != "localhost" or app.username is not None
                    or app.fragment or app.query or app.path):
                raise ValueError("Passkey fixture requires a local HTTPS origin")
            directory = Path(mailbox)
            if not directory.is_absolute() or not directory.is_dir() or directory.stat().st_mode & 0o077:
                raise ValueError("Passkey fixture requires a private local mailbox")
            settings = {"NEXUS_AUTH_DEV_MAILBOX": str(directory)}
            for project in project_ids:
                if not re.fullmatch(r"[a-f0-9]{24}", project):
                    raise ValueError("Invalid passkey fixture project")
                settings[f"NEXUS_AUTH_{project.upper()}_PASSKEY_ORIGIN"] = origin
            return launch_core(db_port, settings)

        def start_smtp_replica(settings, binary):
            keys = {"NEXUS_SMTP_ADDR", "NEXUS_SMTP_FROM", "NEXUS_SMTP_USER", "NEXUS_SMTP_PASSWORD",
                    "NEXUS_AUTH_LINK_URL", "SSL_CERT_FILE"}
            if set(settings) != keys or not all(settings.values()):
                raise ValueError("Expected disposable SMTP relay settings")
            host, port = settings["NEXUS_SMTP_ADDR"].rsplit(":", 1)
            if host != "127.0.0.1" or not port.isdecimal() or not 1 <= int(port) <= 65535:
                raise ValueError("SMTP fixture must use an IPv4 loopback relay")
            if not Path(settings["SSL_CERT_FILE"]).is_file():
                raise ValueError("Missing local SMTP test CA")
            credentials.append(settings["NEXUS_SMTP_PASSWORD"])
            return launch_core(db_port, settings, binary)

        def start_oidc_replica(settings):
            groups = {}
            for key, value in settings.items():
                if key == "SSL_CERT_FILE":
                    continue
                match = re.fullmatch(r"NEXUS_AUTH_([0-9A-F]{24})_OIDC_(CLIENT_SECRET|CLIENT_ID|REDIRECT_URL|ISSUER)", key)
                if not match or not value:
                    raise ValueError("Expected project-scoped OIDC test settings")
                group, option = match.groups()
                groups.setdefault(group, set()).add(option)
                if option in ("ISSUER", "REDIRECT_URL"):
                    uri = urlsplit(value)
                    if (uri.scheme != "https" or uri.username is not None or uri.fragment
                            or not ipaddress.ip_address(uri.hostname).is_loopback):
                        raise ValueError("OIDC test endpoints must use loopback HTTPS")
                if option == "CLIENT_SECRET":
                    credentials.append(value)
            expected = {"CLIENT_ID", "CLIENT_SECRET", "REDIRECT_URL", "ISSUER"}
            if not groups or any(options != expected for options in groups.values()):
                raise ValueError("Incomplete local OIDC settings")
            if not Path(settings.get("SSL_CERT_FILE", "")).is_file():
                raise ValueError("Missing local OIDC test CA")
            return launch_core(db_port, settings)

        def start_replica():
            return start_core_on_port(db_port)

        base, process = launch_core(db_port, {}, provision_core or core)
        probe = Api(base, admin)
        try:
            if probe.call("GET", "/v1/projects") != []:
                raise FixtureError("The private database must start without existing projects")
        finally:
            probe.close()

        yield PrivateDatabaseCore(
            base=base, admin=admin, container=cid, process=process,
            crash=crash, start_database=start_database, start_replica=start_replica,
            start_core_on_port=start_core_on_port, start_oidc_replica=start_oidc_replica,
            start_smtp_replica=start_smtp_replica, start_passkey_replica=start_passkey_replica,
            _contains_credential=lambda text: any(value in text for value in credentials),
        )


def run(core):
    from database_recovery import exercise

    with private_database_core(core) as fixture:
        report = exercise(fixture.base, fixture.admin, fixture.crash, fixture.start_database,
                          lambda: fixture.process.poll() is None)
        return fixture.serialize_report(report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--output", type=Path, help="Also write the JSON report to this path")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    try:
        output = run(args.core)
        if args.output:
            args.output.write_text(output, encoding="utf-8")
        sys.stdout.write(output)
    except KeyboardInterrupt:
        sys.exit(130)
    except FixtureError as exc:
        print(f"Database recovery fixture failed: {exc}.", file=sys.stderr)
        sys.exit(1)
    except (ImportError, OSError, RuntimeError, AssertionError, ValueError, subprocess.SubprocessError) as exc:
        # Exception payloads can include provider output or private environment details.
        print(f"Database recovery fixture failed ({type(exc).__name__}).", file=sys.stderr)
        sys.exit(1)
