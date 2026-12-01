#!/usr/bin/env python3
"""Compare two independent PHP and Flask catalog exports with a frozen bookstore."""

import argparse
from contextlib import closing, ExitStack
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile

from local_client import Api, Project
from php_catalog_fixture import export_target, install_laravel, new_keys, php_catalog_app, php_version
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_standalone_catalog import (PUBLIC_FIELDS, ROOT, SELLER_FIELDS, SPEC, catalog_app, export,
                                    prepare, private_json, reads, scoped_contract, source_offline)
from run_standalone_flask import clean_env, inspect_bundle


def verify_exports(targets, frozen, project_id, excluded):
    files = {name: inspect_bundle(path, [*excluded, "private_ledger_reference"],
                                  entrypoint="app.py" if name == "flask" else "public/index.php")
             for name, path in targets.items()}
    verify(len({bundle["catalog.sqlite"] for bundle in files.values()}) == 1,
           "Generated catalogs have different SQLite contents")
    expected = {"project_id": project_id, "resource": "books", "definition_version": frozen["version"],
                "definition_digest": frozen["digest"], "catalog_sha256": files["php"]["catalog.sqlite"],
                "scopes": {"catalog": PUBLIC_FIELDS, "seller_a": SELLER_FIELDS, "seller_b": SELLER_FIELDS}}
    for name, path in targets.items():
        manifest = json.loads((path / "manifest.json").read_bytes())
        verify(manifest == {**expected, "format": f"nexuscore.{name}-catalog.v1"},
               f"Unexpected {name} catalog manifest")
    verify(set(files["php"]) == {"catalog.php", "public/index.php", "catalog.sqlite", "manifest.json", "README.md"},
           "PHP output differs from the standalone file contract")
    if "laravel" in files:
        bundle = files["laravel"]
        verify("composer.lock" in bundle and "artisan" in bundle and
               {name for name in bundle if name.startswith("public/")} == {"public/index.php"} and
               all("vendor" not in Path(name).parts and ".env" not in Path(name).parts for name in bundle),
               "Laravel project has an unexpected public root, dependency or environment file")
    return files


def private_file_controls(base, files):
    """Try each packaged operator file at the ordinary public URL for its name."""
    statuses = {}
    with closing(Api(base)) as browser:
        for name, digest in files.items():
            if name.startswith("public/"):
                continue
            status, body = browser.raw("GET", "/" + name)
            verify(status in (403, 404) and hashlib.sha256(body).hexdigest() != digest,
                   "PHP served an operator file from the public document root")
            statuses[name] = status
    return statuses


def detached_reads(php, directory, work, target, project, source, books, tokens, flask_keys, files, version):
    keys = new_keys(tokens)
    config = work / (target + "-keys")
    private_json(config, keys)
    route = project.data("books")
    if target == "laravel":
        subprocess.run([php, "artisan", "optimize", "--no-interaction"], cwd=directory,
                       env=clean_env(), check=True, timeout=30, stdout=subprocess.DEVNULL)
    with php_catalog_app(php, directory, config) as base:
        observed = reads(base, project.path, keys, books, version)
        verify(observed == source, f"Detached {target} data visibility differs from NexusCore")
        private_routes = private_file_controls(base, files)
        for refused in (tokens["catalog"], flask_keys["catalog"]):
            with closing(Api(base, refused)) as client:
                client.call("GET", route, expect=(403,))
        with closing(Api(base)) as anonymous:
            anonymous.call("GET", route, expect=(401,))
        with closing(Api(base, keys["catalog"])) as catalog:
            catalog.call("POST", route, {"title": "New title"}, expect=(405,))
            catalog.call("GET", route + "?scope=seller_a", expect=(400,))
            project_id = project.path.rsplit("/", 1)[1]
            foreign_id = project_id[:-1] + ("0" if project_id[-1] != "0" else "1")
            catalog.call("GET", "/v1/projects/" + foreign_id + "/data/books", expect=(403,))

    rotated = {**keys, "seller_a": secrets.token_urlsafe(32)}
    rotated_config = work / (target + "-rotated-keys")
    private_json(rotated_config, rotated)
    if target == "laravel":
        subprocess.run([php, "artisan", "optimize:clear", "--no-interaction"], cwd=directory,
                       env=clean_env(), check=True, timeout=30, stdout=subprocess.DEVNULL)
    with php_catalog_app(php, directory, rotated_config) as base:
        restarted = reads(base, project.path, rotated, books, version)
        verify(restarted == source, f"Restarting {target} changed catalog data visibility")
        with closing(Api(base, keys["seller_a"])) as previous:
            previous.call("GET", route, expect=(403,))
    return {"after_source_shutdown": observed["calls"], "after_restart": restarted["calls"],
            "previous_seller_key_after_rotation_http": 403, "write_http": 405, "private_urls": private_routes}, [
                *keys.values(), *rotated.values()]


def publish_example(directory, destination):
    sys.path.insert(0, str(ROOT / "sdk/standalone"))
    from export_flask import publish_directory
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        staged = Path(temp) / "catalog"
        shutil.copytree(directory, staged)
        publish_directory(staged, destination)


def run(core, python, php, example_out, composer=None, laravel_example_out=None):
    host = php_version(php)
    outputs = {name: path for name, path in (("php", example_out), ("laravel", laravel_example_out)) if path}
    if laravel_example_out and not composer:
        raise ValueError("A Laravel example needs --composer")
    if len(set(outputs.values())) != len(outputs) or any(os.path.lexists(path) for path in outputs.values()):
        raise ValueError("Choose a distinct new directory for each example")
    with tempfile.TemporaryDirectory(prefix="nexus-php-reads-") as tmp:
        work = Path(tmp)
        mailbox = work / "mail"
        mailbox.mkdir(mode=0o700)
        targets = {name: work / name for name in ("flask", "php")}
        if composer:
            targets["laravel"] = work / "laravel"
        with private_database_core(core) as fixture, ExitStack() as users:
            project = Project(fixture.base, fixture.admin, "export-publisher-catalog")
            users.callback(project.editor.close)
            users.callback(project.deploy.close)
            project_id = project.path.rsplit("/", 1)[1]
            version = project.provision(SPEC)
            frozen = project.editor.call("POST", project.path + "/freeze", {})
            verify(frozen["mode"] == "production" and frozen["version"] == version, "Source is not frozen")
            tokens, books, members, excluded, setup = prepare(project, fixture, users, mailbox)
            source = reads(fixture.base, project.path, tokens, books)
            scoped_contract(project, tokens)
            sources = work / "source-keys.json"
            private_json(sources, tokens)
            export(fixture.base, project_id, sources, targets["flask"], success=True)
            export_target("php", fixture.base, project_id, sources, targets["php"])
            if composer:
                export_target("laravel", fixture.base, project_id, sources, targets["laravel"])
            files = verify_exports(targets, frozen, project_id, excluded)
            project.editor.call("DELETE", project.path + "/users/" + members["seller_a"] + "/role")
            export_target("php", fixture.base, project_id, sources, work / "revoked-export", success=False)
            if composer:
                export_target("laravel", fixture.base, project_id, sources, work / "revoked-laravel", success=False)
            sources.unlink()

        source_offline(fixture, setup)
        flask_keys = new_keys(tokens)
        flask_config = work / "flask-keys"
        private_json(flask_config, flask_keys)
        with catalog_app(python, targets["flask"], flask_config) as base:
            flask = reads(base, project.path, flask_keys, books, version)
        verify(flask == source, "Detached Flask data visibility differs from NexusCore")

        php_report, secrets_used = detached_reads(php, targets["php"], work, "php", project, source, books,
                                                  tokens, flask_keys, files["php"], version)
        excluded.extend([*flask_keys.values(), *secrets_used])
        laravel_report = None
        if composer:
            live = work / "installed-laravel"
            shutil.copytree(targets["laravel"], live)
            installation = install_laravel(php, composer, live, work / "composer-home")
            result, secrets_used = detached_reads(php, live, work, "laravel", project, source, books,
                                                 tokens, flask_keys, files["laravel"], version)
            verify(hashlib.sha256((live / "catalog.sqlite").read_bytes()).hexdigest() == files["laravel"]["catalog.sqlite"],
                   "Installed Laravel runtime modified the catalog database")
            laravel_report = {**installation, **result, "artisan_optimize_and_clear_passed": True,
                              "generated_files_sha256": files["laravel"]}
            excluded.extend(secrets_used)
        for name, directory in targets.items():
            entrypoint = "app.py" if name == "flask" else "public/index.php"
            verify(inspect_bundle(directory, excluded, entrypoint=entrypoint) == files[name],
                   f"{name} modified its exported catalog")
        report = {"result": "passed", "runtime": host, "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
                  "source_mode": frozen["mode"], "definition_version": version, "source_rows": len(books),
                  "source": source, "flask_after_source_shutdown": flask["calls"],
                  "php_after_source_shutdown": php_report["after_source_shutdown"], "php_after_restart": php_report["after_restart"],
                  "source_apis_stopped": 2, "source_database_removed": True, "source_assigned_role_sellers": 2,
                  "identical_sqlite_and_scope_metadata": True, "revoked_source_seller_reexport_refused": True,
                  "php_previous_seller_key_after_rotation_http": 403, "php_write_http": 405,
                  "php_private_urls": php_report["private_urls"], "source_secrets_and_unselected_rows_excluded": True,
                  "generated_files_sha256": files["php"]}
        if laravel_report:
            report["laravel"] = laravel_report
        evidence = fixture.serialize_report(report)
        for name, destination in outputs.items():
            publish_example(targets[name], destination)
        return evidence


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--python", required=True, type=os.path.abspath, help="Flask virtual environment interpreter")
    parser.add_argument("--php", required=True, type=executable, help="PHP CLI with PDO SQLite")
    parser.add_argument("--example-out", type=Path, help="new directory for the verified synthetic PHP catalog")
    parser.add_argument("--composer", type=executable, help="also install and check the locked Laravel application")
    parser.add_argument("--laravel-example-out", type=Path, help="new directory for the verified Laravel source")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args.core, args.python, args.php, args.example_out.absolute() if args.example_out else None,
                 args.composer, args.laravel_example_out.absolute() if args.laravel_example_out else None)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
