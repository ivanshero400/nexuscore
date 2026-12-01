#!/usr/bin/env python3
"""Measure the generated PHP and Laravel bookstores on local Nginx/PHP-FPM pools."""

import argparse
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile

from load import host_limits, proc_usage
from php_catalog_fixture import install_laravel, php_version, prepare_bookstore
from releases import verify
from run_database_recovery import executable, interrupt
from run_php_fpm_catalog import exercise_workers, fpm_catalog_app
from run_standalone_catalog import private_json
from run_standalone_catalog_load import CLIENTS, QUEUE_CAPACITY, RATES, SCOPES, measure, reference_rows
from run_standalone_flask import clean_env
from run_worker_recovery import direct_children


def group_usage(pids):
    stats = [proc_usage(pid) for pid in pids]
    return {name: sum(stat[name] for stat in stats) for name in ("cpu_seconds", "rss_bytes")}


def fpm_options(command, expect_enabled):
    result = subprocess.run([command, "-y", os.devnull, "-i"], env=clean_env(), capture_output=True, text=True,
                            timeout=10, check=True)
    lines = set(result.stdout.splitlines())
    enabled = "Opcode Caching => Up and Running" in lines
    verify(enabled == expect_enabled, "The FPM executables must provide the specified OPcache settings")
    if enabled:
        verify("JIT => Disabled" in lines, "Disable JIT for the OPcache comparison")
    version = next(line.split(" => ")[1] for line in lines if line.startswith("PHP Version => "))
    return {"php": version, "opcache_running": enabled, "jit_enabled": False}


@contextmanager
def artisan_caches(php, app):
    def artisan(command):
        completed = subprocess.run([php, "artisan", command, "--no-interaction", "--no-ansi"], cwd=app, env=clean_env(),
                                   stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45, check=True)
        verify("FAIL" not in completed.stdout.split(), f"An Artisan {command} subcommand failed")

    cache = app / "bootstrap/cache"
    baseline = {path.name for path in cache.glob("*.php")}
    generated = set()
    result = {"cleared_after_pool_shutdown": False}
    try:
        artisan("optimize")
        generated = {path.name for path in cache.glob("*.php")} - baseline
        verify("config.php" in generated and "events.php" in generated and
               any(name.startswith("routes-") for name in generated), "Artisan did not build the expected caches")
        result["new_bootstrap_files"] = sorted(generated)
        yield result
    finally:
        artisan("optimize:clear")
        verify(all(not (cache / name).exists() for name in generated), "Artisan left optimized caches on disk")
        result["cleared_after_pool_shutdown"] = True


def benchmark(args):
    if os.geteuid() == 0:
        raise RuntimeError("Run the local static FPM pools as an unprivileged user")
    if os.environ.get("COMPOSER_DISABLE_NETWORK") != "1" or not os.environ.get("COMPOSER_CACHE_DIR"):
        raise RuntimeError("Use an existing private Composer cache and set COMPOSER_DISABLE_NETWORK=1")
    started = datetime.now(timezone.utc).isoformat()
    configs = {"plain": fpm_options(args.fpm, False), "opcache": fpm_options(args.fpm_opcache, True)}
    versions = php_version(args.php)
    verify(configs["plain"]["php"] == configs["opcache"]["php"] == versions["php"], "Different PHP versions")
    nginx = subprocess.run([args.nginx, "-v"], env=clean_env(), capture_output=True, check=True, text=True)
    stages = {}
    with tempfile.TemporaryDirectory(prefix="nx-fpm-load-") as tmp:
        work = Path(tmp)
        php = prepare_bookstore(args.catalog, work / "php", "php")
        laravel = prepare_bookstore(args.laravel, work / "laravel", "laravel")
        verify({k: v for k, v in php.items() if k != "format"} ==
               {k: v for k, v in laravel.items() if k != "format"}, "Use two exports of the same snapshot")
        framework = install_laravel(args.php, args.composer, work / "laravel", work / "composer-home")["framework"]
        keys = {alias: secrets.token_urlsafe(32) for alias in SCOPES}
        key_file = work / "keys.json"
        private_json(key_file, keys)
        route = f"/v1/projects/{php['project_id']}/data/books?sort=id"
        version = str(php["definition_version"])
        modes = [("php", "plain"), ("php", "opcache"), ("laravel", "opcache"), ("laravel", "plain")]
        if args.artisan_cache:
            modes.append(("laravel", "opcache_artisan"))
        for target, mode in modes:
            name = f"{target}_{mode}"
            app = work / target
            binary = args.fpm if mode == "plain" else args.fpm_opcache
            caches = artisan_caches(args.php, app) if mode == "opcache_artisan" else nullcontext()
            with caches as cached, fpm_catalog_app(binary, args.nginx, app, key_file, work / name) as gateway:
                oracle = reference_rows(gateway.base, route, keys, version)
                workers = gateway.workers()
                ngx_workers = direct_children(gateway.nginx)
                verify(len(ngx_workers) == 1 and len(workers) == 2, "Unexpected private gateway process count")
                warm = exercise_workers(gateway, route, keys, oracle, workers, version)
                pids = (gateway.master.pid, gateway.nginx.pid, *workers, *ngx_workers)
                measured = [measure(gateway.base, route, keys, version, oracle, pids, rate, 5, sample_usage=group_usage)
                            for rate in RATES]
                verify(gateway.workers() == workers and direct_children(gateway.nginx) == ngx_workers,
                       "Pool membership changed while sampling CPU and memory")
            stages[name] = {"warmup_verified_reads_across_both_workers": warm, "stages": measured}
            if cached is not None:
                stages[name]["artisan_optimize"] = cached
    return {"started_utc": started, "completed_utc": datetime.now(timezone.utc).isoformat(),
            "catalog_sha256": php["catalog_sha256"], "definition_version": php["definition_version"],
            "server": {"nginx": (nginx.stdout + nginx.stderr).strip(), "nginx_workers": 1, "static_fpm_workers": 2,
                       "laravel": framework, "fpm_modes": configs},
            "workload": "round-robin authenticated public and two seller listings in UUID order",
            "resources": "CPU and RSS summed across both masters and all three fixed workers; RSS counts shared pages per process",
            "load_host": host_limits(), "client_workers": CLIENTS, "client_queue_capacity": QUEUE_CAPACITY,
            "seconds_per_stage": 5, "runs": stages,
            "verified_all_sent_responses": all(s["errors"] == 0 for run in stages.values() for s in run["stages"])}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("php", "composer", "nginx", "fpm", "fpm-opcache"):
        parser.add_argument("--" + name, required=True, type=executable)
    parser.add_argument("--catalog", required=True, type=Path, help="standalone PHP test bookstore")
    parser.add_argument("--laravel", required=True, type=Path, help="Laravel export of the same test bookstore")
    parser.add_argument("--artisan-cache", action="store_true", help="also measure warm OPcache with Laravel artisan optimize")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = benchmark(args)
    encoded = json.dumps(report, indent=2) + "\n"
    if args.output:
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")
    sys.exit(0 if report["verified_all_sent_responses"] else 1)
