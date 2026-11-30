#!/usr/bin/env python3
"""Run queue_recovery.py against a fresh, disposable local PostgreSQL and API."""

import argparse
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

from local_client import Api
from restart import stop, wait_ready


class FixtureError(RuntimeError):
    """A fixture-owned diagnostic containing no credentials or server response."""


def executable(value):
    found = shutil.which(value)
    path = Path(found or value).resolve()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise argparse.ArgumentTypeError("Expected an executable path")
    return str(path)


def local_docker():
    endpoint = os.environ.get("DOCKER_HOST")
    if os.environ.get("DOCKER_CONTEXT") or not endpoint:
        endpoint = subprocess.check_output(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
            text=True, stderr=subprocess.DEVNULL, timeout=10,
        ).strip()
    if not endpoint.startswith(("unix://", "npipe://")):
        raise FixtureError("Select a local Docker socket to run the disposable fixture")
    return ["docker", "--host", endpoint]


def wait_database(docker, container):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        ready = subprocess.run(
            [*docker, "exec", container, "pg_isready", "-q", "-h", "127.0.0.1", "-U", "postgres", "-d", "nexus"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8,
        )
        if ready.returncode == 0:
            return
        time.sleep(0.25)
    raise FixtureError("The disposable PostgreSQL instance did not become ready")


def signal_group(group, sig):
    try:
        os.killpg(group, sig)
    except ProcessLookupError:
        return False
    return True


def stop_scenario(child):
    if child.poll() is None:
        # Let the Python scenario unwind its ExitStack and stop its own workers.
        child.send_signal(signal.SIGINT)
        try:
            child.wait(timeout=4)
        except subprocess.TimeoutExpired:
            pass
    if signal_group(child.pid, signal.SIGTERM):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            child.poll()
            if not signal_group(child.pid, 0):
                break
            time.sleep(0.05)
        else:
            signal_group(child.pid, signal.SIGKILL)
    child.wait()


def run_scenario(command, directory, env):
    interrupted = False

    def request_stop(signum, frame):
        nonlocal interrupted
        interrupted = True

    # A signal during Popen must leave us time to capture the new process group.
    previous = {sig: signal.signal(sig, request_stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    child = None
    try:
        child = subprocess.Popen(command, cwd=directory, stdin=subprocess.DEVNULL, env=env,
                                 start_new_session=True)
        while not interrupted:
            try:
                result = child.wait(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        try:
            if child is not None:
                stop_scenario(child)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    if interrupted:
        raise KeyboardInterrupt
    return result


def run(args):
    if os.name != "posix":
        raise FixtureError("The queue fixture requires POSIX process groups")
    scenario = Path(__file__).with_name("queue_recovery.py")
    if not scenario.is_file():
        raise FixtureError("The queue recovery scenario file is missing")
    docker = local_docker()
    password = secrets.token_hex(32)
    token = secrets.token_hex(32)
    # The native processes receive only their fixture-specific configuration.
    native_env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT") if k in os.environ}
    with tempfile.TemporaryDirectory(prefix="nexus-queue-fixture-") as tmp:
        cidfile = Path(tmp) / "postgres.cid"
        process = None
        try:
            try:
                subprocess.run(
                    [*docker, "run", "--pull=never", "--detach", "--rm", "--cidfile", str(cidfile),
                     "--name", "nexus-queue-" + secrets.token_hex(8),
                     "--publish", "127.0.0.1::5432", "--tmpfs", "/var/lib/postgresql/data:rw,nosuid,nodev",
                     "--env", "POSTGRES_DB=nexus", "--env", "POSTGRES_PASSWORD", "postgres:17-alpine"],
                    env={**os.environ, "POSTGRES_PASSWORD":password}, check=True,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except subprocess.CalledProcessError as exc:
                raise FixtureError("Docker could not start the fixture; ensure postgres:17-alpine is available locally") from exc
            container = cidfile.read_text().strip()
            wait_database(docker, container)
            bound = subprocess.check_output([*docker, "port", container, "5432/tcp"], text=True).strip()
            host, port = bound.rsplit(":", 1)
            if host != "127.0.0.1" or not port.isdigit():
                raise FixtureError("Docker did not bind PostgreSQL to a private loopback port")
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                api_port = listener.getsockname()[1]
            base = f"http://127.0.0.1:{api_port}"
            process = subprocess.Popen(
                [args.core], cwd=tmp,
                env={**native_env, "TMPDIR":tmp, "NEXUS_LISTEN":f"127.0.0.1:{api_port}",
                     "NEXUS_DATABASE_URL":f"postgres://postgres:{password}@127.0.0.1:{port}/nexus?sslmode=disable",
                     "NEXUS_ADMIN_TOKEN":token},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                wait_ready(process, base)
            except AssertionError as exc:
                raise FixtureError("The private API exited or did not pass its readiness check") from exc
            probe = Api(base, token)
            try:
                if probe.call("GET", "/v1/projects") != []:
                    raise FixtureError("The fixture control plane must start empty")
            except AssertionError as exc:
                raise FixtureError("The private API rejected the fixture's control-plane check") from exc
            finally:
                probe.close()
            command = [sys.executable, str(scenario.resolve()), "--base", base, "--worker", args.worker]
            if args.output:
                command.extend(["--output", str(args.output.resolve())])
            # The scenario owns JSON stdout. Database and control credentials stay out of argv.
            child_env = {**native_env, "TMPDIR":tmp, "NEXUS_ADMIN_TOKEN":token, "PYTHONDONTWRITEBYTECODE":"1"}
            return run_scenario(command, tmp, child_env)
        finally:
            if process is not None:
                stop(process)
            if cidfile.is_file():
                container = cidfile.read_text().strip()
                if container:
                    subprocess.run([*docker, "rm", "--force", "--volumes", container], check=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)


def interrupt(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--worker", required=True, type=executable)
    parser.add_argument("--output", type=Path, help="Pass a report destination to the scenario")
    options = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    try:
        sys.exit(run(options))
    except KeyboardInterrupt:
        sys.exit(130)
    except FixtureError as exc:
        print(f"Queue recovery fixture failed: {exc}.", file=sys.stderr)
        sys.exit(1)
    except (OSError, RuntimeError, AssertionError, subprocess.SubprocessError) as exc:
        # Keep native environment, database URL and credentials out of diagnostics.
        print(f"Queue recovery fixture failed ({type(exc).__name__}).", file=sys.stderr)
        sys.exit(1)
