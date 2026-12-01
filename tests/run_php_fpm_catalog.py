#!/usr/bin/env python3
"""Exercise a loopback Nginx/PHP-FPM catalog through worker loss and master restart."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, ExitStack
import json
import os
from pathlib import Path
import re
import secrets
import select
import signal
import stat
import subprocess
import tempfile
import time

from local_client import Api
from php_catalog_fixture import install_laravel, new_keys, php_version, prepare_bookstore
from releases import verify
from restart import stop, wait_ready
from run_database_recovery import executable, interrupt, loopback_port
from run_standalone_catalog import private_json
from run_standalone_catalog_load import metadata_ok, reference_rows
from run_standalone_flask import clean_env
from run_worker_recovery import direct_children


def wait_for(check, message, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(message)


def configs(run_dir, directory, key_file, port, inventory_db=None, project_db=None):
    # Keep config interpolation limited to fixture-controlled local paths.
    paths = [run_dir, directory, key_file]
    verify(inventory_db is None or project_db is None, "Select one database layout")
    paths.extend(path for path in (inventory_db, project_db) if path is not None)
    for path in paths:
        verify(re.fullmatch(r"[A-Za-z0-9_./-]+", str(path)), "Use simple paths in the private gateway fixture")
    sock = run_dir / "fpm.sock"
    verify(len(os.fsencode(sock)) < 108, "Use a shorter fixture path for the Unix socket")
    if project_db is not None:
        environment = f"env[NEXUS_PROJECT_GRANTS_FILE] = {key_file}\nenv[NEXUS_PROJECT_DB] = {project_db}"
    elif inventory_db is None:
        environment = f"env[NEXUS_CATALOG_KEYS_FILE] = {key_file}"
    else:
        environment = f"env[NEXUS_INVENTORY_KEYS_FILE] = {key_file}\nenv[NEXUS_INVENTORY_DB] = {inventory_db}"
    (run_dir / "fpm.conf").write_text(f"""[global]
pid = {run_dir}/fpm.pid
error_log = {run_dir}/fpm-error.log
daemonize = no
[catalog]
listen = {sock}
listen.mode = 0600
pm = static
pm.max_children = 2
clear_env = yes
{environment}
access.log = {run_dir}/fpm-access.log
access.format = "%p %s"
php_admin_flag[display_errors] = off
""")
    temporary = ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
    paths = "\n".join(f"    {name}_temp_path {run_dir}/{name};" for name in temporary)
    (run_dir / "nginx.conf").write_text(f"""worker_processes 1;
pid {run_dir}/nginx.pid;
error_log {run_dir}/nginx-error.log notice;
events {{ worker_connections 128; }}
http {{
    access_log off;
    server_tokens off;
{paths}
    server {{
        listen 127.0.0.1:{port};
        server_name localhost;
        root {directory}/public;
        location / {{
            fastcgi_pass unix:{sock};
            fastcgi_param SCRIPT_FILENAME $document_root/index.php;
            fastcgi_param SCRIPT_NAME /index.php;
            fastcgi_param DOCUMENT_ROOT $document_root;
            fastcgi_param REQUEST_URI $request_uri;
            fastcgi_param QUERY_STRING $query_string;
            fastcgi_param REQUEST_METHOD $request_method;
            fastcgi_param CONTENT_TYPE $content_type;
            fastcgi_param CONTENT_LENGTH $content_length;
            fastcgi_param HTTP_AUTHORIZATION $http_authorization;
            fastcgi_param HTTP_IDEMPOTENCY_KEY $http_idempotency_key if_not_empty;
            fastcgi_param HTTP_ACCEPT $http_accept;
            fastcgi_param HTTP_HOST $http_host;
            fastcgi_param REMOTE_ADDR $remote_addr;
            fastcgi_param SERVER_NAME $server_name;
            fastcgi_param SERVER_PORT $server_port;
            fastcgi_param SERVER_PROTOCOL $server_protocol;
            fastcgi_param REDIRECT_STATUS 200;
        }}
    }}
}}
""")


class Gateway:
    def __init__(self, fpm, nginx, directory, key_file, run_dir, stack, inventory_db=None, project_db=None):
        self.fpm = fpm
        self.run_dir = run_dir
        self.stack = stack
        port = loopback_port()
        self.base = f"http://127.0.0.1:{port}"
        configs(run_dir, directory, key_file, port, inventory_db, project_db)
        self.start_master()
        self.nginx = self.launch([nginx, "-p", str(run_dir), "-c", run_dir / "nginx.conf", "-g", "daemon off;"])
        wait_ready(self.nginx, self.base)
        verify(int((run_dir / "nginx.pid").read_text()) == self.nginx.pid, "Unexpected Nginx master pid")

    def launch(self, command):
        process = subprocess.Popen(command, cwd=self.run_dir, env=clean_env(), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.stack.callback(stop, process)
        return process

    def start_master(self):
        self.master = self.launch([self.fpm, "-F", "-O", "-y", self.run_dir / "fpm.conf"])
        pid_file, sock = self.run_dir / "fpm.pid", self.run_dir / "fpm.sock"

        def ready():
            verify(self.master.poll() is None, "Private FPM master exited during startup")
            return (pid_file.exists() and pid_file.read_text().strip() == str(self.master.pid)
                    and sock.exists() and stat.S_ISSOCK(sock.stat().st_mode) and len(self.workers()) == 2)
        wait_for(ready, "Private FPM master did not initialize its two workers")

    def workers(self):
        return direct_children(self.master)


@contextmanager
def fpm_catalog_app(fpm, nginx, directory, key_file, run_dir, *, inventory_db=None, project_db=None):
    run_dir = Path(run_dir).absolute()
    run_dir.mkdir(mode=0o700)
    with ExitStack() as stack:
        yield Gateway(fpm, nginx, Path(directory).absolute(), Path(key_file).absolute(), run_dir, stack, inventory_db, project_db)


def exercise_workers(gateway, route, keys, expected, workers, version):
    """Confirm both workers actually served checked scoped reads via FPM's local access log."""
    access = gateway.run_dir / "fpm-access.log"
    start = access.stat().st_size

    def batch(alias):
        with closing(Api(gateway.base, keys[alias])) as client:
            for _ in range(4):
                status, raw, headers = client.raw_with_headers("GET", route)
                verify(status == 200 and raw == expected[alias] and metadata_ok(headers, version),
                       "Catalog changed data, scope or headers behind FastCGI")

    with ThreadPoolExecutor(3) as pool:
        for count in range(1, 13):
            list(pool.map(batch, keys))
            with access.open("rb") as stream:
                stream.seek(start)
                served = {int(line.split()[0]) for line in stream if re.fullmatch(rb"[0-9]+ 200\n", line)}
            if workers <= served:
                return count * len(keys) * 4
    raise AssertionError("Both FPM workers did not serve scoped reads")


def replace_worker(gateway, original):
    pid = min(original)
    fd = os.pidfd_open(pid)
    try:
        status = Path(f"/proc/{pid}/status").read_text()
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0 ")
        verify(gateway.master.poll() is None and pid in gateway.workers() and
               int(re.search(r"^PPid:\s+(\d+)$", status, re.M).group(1)) == gateway.master.pid and
               cmd == b"php-fpm: pool catalog", "The candidate worker does not belong to this test pool")
        start = time.monotonic()
        signal.pidfd_send_signal(fd, signal.SIGKILL)
        exited = select.poll()
        exited.register(fd, select.POLLIN)
        verify(exited.poll(3000), "Exact test-owned worker did not exit")
    finally:
        os.close(fd)

    def replaced():
        active = gateway.workers()
        return active if len(active) == 2 and pid not in active and original - {pid} <= active else None
    new = wait_for(replaced, "FPM failed to replace the interrupted worker")
    return new, round(1000 * (time.monotonic() - start), 3)


def drill(target, args, work):
    source = args.php_catalog if target == "php" else args.laravel
    app = work / "catalog"
    manifest = prepare_bookstore(source, app, target)
    framework = None
    if target == "laravel":
        framework = install_laravel(args.php, args.composer, app, work / "composer-home")["framework"]
    keys = new_keys(manifest["scopes"])
    key_file = work / "keys.json"
    private_json(key_file, keys)
    route = f"/v1/projects/{manifest['project_id']}/data/books?sort=id"
    version = str(manifest["definition_version"])
    with fpm_catalog_app(args.fpm, args.nginx, app, key_file, work / "gateway") as gateway:
        bodies = reference_rows(gateway.base, route, keys, version)
        original = gateway.workers()
        initial = exercise_workers(gateway, route, keys, bodies, original, version)
        replacement, replacement_ms = replace_worker(gateway, original)
        recovered = exercise_workers(gateway, route, keys, bodies, replacement, version)
        statuses = {}
        with closing(Api(gateway.base, keys["catalog"])) as public:
            for private in ("manifest.json", "catalog.sqlite", "catalog.php"):
                status, _, _ = public.raw_with_headers("GET", "/" + private)
                verify(status == 404, "Private file was reachable through Nginx")
                statuses[private] = status
            public.call("GET", route + "&fields=seller_note", expect=(400,))
            public.call("POST", route, {}, expect=(405,))

        # Leave Nginx on its existing listener and lose only this fixture's own FPM master.
        stop(gateway.master)
        with closing(Api(gateway.base, keys["catalog"])) as public:
            status, raw = public.raw("GET", route)
            verify(status == 502 and b"Moon Atlas" not in raw, "Stopped upstream did not produce a clean 502")
        rotated = {**keys, "seller_a": secrets.token_urlsafe(32)}
        next_keys = work / "new-keys.json"
        private_json(next_keys, rotated)
        os.replace(next_keys, key_file)
        start = time.monotonic()
        gateway.start_master()
        with closing(Api(gateway.base, keys["seller_a"])) as old:
            old.call("GET", route, expect=(403,))
        new_bodies = reference_rows(gateway.base, route, rotated, version)
        verify(new_bodies == bodies and gateway.nginx.poll() is None, "Nginx restart recovery changed scoped response data")
        recovery_ms = round(1000 * (time.monotonic() - start), 3)
        after_restart = exercise_workers(gateway, route, rotated, bodies, gateway.workers(), version)
    return {"target": target, "laravel_framework": framework, "database_sha256": manifest["catalog_sha256"],
            "verified_reads_before_fault": initial, "worker_interrupted_via": "pidfd SIGKILL",
            "original_other_worker_survived": True, "replacement_observed_ms": replacement_ms,
            "verified_reads_on_repaired_pool": recovered, "private_files_http": statuses,
            "forbidden_field_http": 400, "write_http": 405, "no_upstream_http": 502,
            "verified_restart_ms": recovery_ms, "previous_seller_key_http": 403,
            "verified_reads_on_new_master": after_restart, "nginx_listener_preserved": True}


def run(args):
    if os.geteuid() == 0 or not hasattr(signal, "pidfd_send_signal"):
        raise RuntimeError("Run this worker interruption fixture as an unprivileged Linux user with pidfd support")
    versions = php_version(args.php)
    for name, command in (("nginx", [args.nginx, "-v"]), ("php_fpm", [args.fpm, "-v"])):
        checked = subprocess.run(command, env=clean_env(), capture_output=True, check=True, timeout=10)
        versions[name] = (checked.stdout + checked.stderr).decode().splitlines()[0]
    targets = {}
    with tempfile.TemporaryDirectory(prefix="nx-fpm-") as tmp:
        for target in ("php", "laravel"):
            work = Path(tmp) / target
            work.mkdir(mode=0o700)
            targets[target] = drill(target, args, work)
    return {"result": "passed", "versions": versions, "server": "Nginx HTTP over loopback to a PHP-FPM Unix socket",
            "fpm_static_workers": 2, "nginx_worker_processes": 1, "targets": targets}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("php", "composer", "nginx", "fpm"):
        parser.add_argument("--" + option, type=executable, required=True)
    parser.add_argument("--catalog", dest="php_catalog", type=Path, required=True, help="verified synthetic PHP export")
    parser.add_argument("--laravel", type=Path, required=True, help="verified synthetic Laravel export")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args)
    raw = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.write_text(raw)
    print(raw, end="")
