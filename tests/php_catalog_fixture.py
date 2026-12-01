"""Launch an exported PHP catalog on loopback for acceptance tests."""

from contextlib import contextmanager
import hashlib
import json
import os
import secrets
import shutil
from pathlib import Path
import subprocess
import sys

from releases import verify
from restart import stop, wait_ready
from run_database_recovery import loopback_port
from run_standalone_catalog import EXPORTER, PUBLIC_FIELDS, SELLER_FIELDS
from run_standalone_flask import clean_env


sys.path.insert(0, str(EXPORTER.parent))
from export_catalog import copy_runtime


def new_keys(scopes):
    return {alias: secrets.token_urlsafe(32) for alias in scopes}


def prepare_bookstore(source, directory, target):
    """Copy the exported test dataset into a fresh directory using this checkout's runtime."""
    directory.mkdir(mode=0o700)
    copy_runtime(directory, target)
    for path in directory.rglob("*"):
        if path.is_file():
            original = source / path.relative_to(directory)
            verify(original.is_file() and not original.is_symlink() and original.read_bytes() == path.read_bytes(),
                   "Supply a bookstore exported by this checkout")
    manifest = json.loads((source / "manifest.json").read_bytes())
    verify(manifest["format"] == f"nexuscore.{target}-catalog.v1" and manifest["resource"] == "books"
           and manifest["scopes"] == {"catalog": PUBLIC_FIELDS, "seller_a": SELLER_FIELDS, "seller_b": SELLER_FIELDS},
           "Expected the synthetic published and two-seller catalog")
    for name in ("manifest.json", "catalog.sqlite"):
        verify((source / name).is_file() and not (source / name).is_symlink(), "Invalid catalog input")
        shutil.copyfile(source / name, directory / name)
    with (directory / "catalog.sqlite").open("rb") as stream:
        verify(hashlib.file_digest(stream, "sha256").hexdigest() == manifest["catalog_sha256"], "Catalog digest differs")
    return manifest


def php_version(php):
    probe = """$db = new PDO('sqlite::memory:');
        echo json_encode(['php' => PHP_VERSION, 'sqlite' => $db->query('select sqlite_version()')->fetchColumn(),
                          'pdo_driver' => $db->getAttribute(PDO::ATTR_DRIVER_NAME)]);"""
    proc = subprocess.run([php, "-r", probe], env=clean_env(), stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=10)
    verify(proc.returncode == 0, "The PHP CLI must have PDO SQLite available")
    version = json.loads(proc.stdout)
    verify(version["pdo_driver"] == "sqlite", "Unexpected PHP database driver")
    return version


def export_target(target, origin, project_id, source_keys, directory, *, resource="books", success=True):
    proc = subprocess.run([sys.executable, "-B", EXPORTER, "--target", target, "--url", origin,
                           "--project-id", project_id, "--resource", resource, "--sources-file", source_keys,
                           "--out", directory], cwd=directory.parent, env=clean_env(),
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=40)
    verify((proc.returncode == 0) == success, f"Unexpected {target} catalog exporter exit {proc.returncode}")
    verify(directory.exists() == success, f"Unexpected {target} catalog output directory")


def install_laravel(php, composer, directory, home, *, inventory=False, project=False):
    """Install the generated lock into a disposable runtime copy; reuse a private Composer cache when supplied."""
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {**clean_env(), "COMPOSER_HOME": str(home), "COMPOSER_NO_INTERACTION": "1"}
    env["PATH"] = str(Path(php).parent) + os.pathsep + env["PATH"]
    for name in ("COMPOSER_CACHE_DIR", "COMPOSER_DISABLE_NETWORK"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    lock = directory / "composer.lock"
    digest = hashlib.sha256(lock.read_bytes()).hexdigest()
    command = [composer, "install", "--no-dev", "--no-scripts", "--no-plugins", "--no-interaction", "--prefer-dist"]
    child = subprocess.run(command, cwd=directory, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=240)
    verify(child.returncode == 0, f"Locked Composer install failed (exit {child.returncode})")
    verify(hashlib.sha256(lock.read_bytes()).hexdigest() == digest, "Composer changed the generated lock")
    version = subprocess.check_output([php, "artisan", "--version"], text=True, cwd=directory, env=env, timeout=20).strip()
    verify(version.startswith("Laravel Framework "), "Laravel framework did not boot from the generated application")
    routes = json.loads(subprocess.check_output([php, "artisan", "route:list", "--json", "--except-vendor"],
                                               cwd=directory, env=env, timeout=20))
    if project:
        verify(any("ProjectController" in route["action"] and "GET" in route["method"].split("|")
                   and "/data/" in route["uri"] for route in routes),
               "Laravel HTTP router did not register the generated project data controller")
        registered = "project_controller_registered"
    else:
        name, controller, verb = ("inventory.reserve", "InventoryController", "POST") if inventory else (
            "catalog.records", "CatalogController", "GET")
        verify(any(route["name"] == name and controller in route["action"] and verb in route["method"].split("|")
                   for route in routes), "Laravel HTTP router did not register the generated controller")
        registered = "inventory_controller_registered" if inventory else "catalog_controller_registered"
    return {"framework": version, "locked_composer_sha256": digest, registered: True,
            "composer_network_disabled": env.get("COMPOSER_DISABLE_NETWORK") == "1"}


@contextmanager
def php_catalog_app(php, directory, key_file):
    bind = f"127.0.0.1:{loopback_port()}"
    base = "http://" + bind
    proc = subprocess.Popen([php, "-S", bind, "-t", "public", "public/index.php"], cwd=directory,
                            env={**clean_env(), "NEXUS_CATALOG_KEYS_FILE": str(key_file)},
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_ready(proc, base)
        verify(proc.poll() is None, "The private PHP server exited before accepting requests")
        yield base
    finally:
        stop(proc)
