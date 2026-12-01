#!/usr/bin/env python3
"""Compare a frozen project's named-role CRUD API with a detached generated Laravel application."""
import argparse
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import UUID

from local_client import Api, Project, local_address
from php_catalog_fixture import install_laravel, php_version
from releases import verify
from restart import stop, wait_ready
from run_database_recovery import executable, interrupt, loopback_port, private_database_core
from run_queue_recovery import local_docker
from run_standalone_catalog import private_json
from run_standalone_flask import clean_env, inspect_bundle
from run_standalone_php_catalog import publish_example

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "sdk/standalone/examples"
EXPORT = ROOT / "sdk/standalone/export_project.py"


def exercise(base, path, grants):
    ids, checks = {}, {}
    with ExitStack() as stack:
        buyers = {k:stack.enter_context(closing(Api(base, token))) for k, token in grants.items()}

        def call(label, role, method, endpoint, body=None, *, expect=200, new=None):
            for key, uid in ids.items():
                endpoint = endpoint.replace("@" + key, uid)
            status, raw = buyers[role].raw(method, path + "/data/" + endpoint, body)
            payload = json.loads(raw)
            verify(status == expect, f"{label}: expected {expect}, received {status} ({payload.get('error', {}).get('code') if isinstance(payload, dict) else ''})")
            if expect == 200:
                if new:
                    uid = str(UUID(payload["id"]))
                    verify(uid == payload["id"] and uid not in ids.values(), "Missing distinct canonical UUID")
                    ids[new] = uid
                normalized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
                for key, uid in ids.items():
                    normalized = normalized.replace(uid, "@" + key)
                checks[label] = [status, json.loads(normalized)]
            else:
                checks[label] = [status, payload["error"]["code"]]
            return payload

        for role in ("east","west"):
            verify(call("empty_" + role, role, "GET", "books") == [], "Expected empty storefront")
        east = call("create_east", "east", "POST", "books", {"title":"Amber", "price":1200, "published":False}, new="amber")
        verify(east == {"id":ids["amber"],"title":"Amber","price":1200,"published":False} and type(east["published"]) is bool, "Incorrect field projection or boolean")
        west = call("create_west", "west", "POST", "books", {"title":"Blue", "price":900}, new="blue")
        verify(west.get("published", "missing") is None, "Optional boolean did not return null")
        call("create_publisher", "east", "POST", "publishers", {"name":"Eastern Press"}, new="press")
        call("west_create_publisher_refused", "west", "POST", "publishers", {"name":"Western"}, expect=403)
        call("east_cannot_delete_publisher", "east", "DELETE", "publishers/@press", expect=403)
        verify(call("west_publisher_list", "west", "GET", "publishers") == [], "Cross-role publisher disclosure")
        call("east_read_book", "east", "GET", "books/@amber")
        call("west_patch_east", "west", "PATCH", "books/@amber", {"price":1}, expect=404)
        call("west_read_east", "west", "GET", "books/@amber", expect=404)
        call("east_delete_west", "east", "DELETE", "books/@blue", expect=404)
        call("east_write_private", "east", "PATCH", "books/@amber", {"note":"hidden"}, expect=400)
        call("east_project_private", "east", "GET", "books?fields=note", expect=400)
        call("east_change_owner", "east", "PATCH", "books/@amber", {"seller":"west"}, expect=400)
        call("east_create_foreign", "east", "POST", "books", {"title":"Other","price":0,"seller":"west"}, expect=400)
        call("missing_required_field", "east", "POST", "books", {"price":1}, expect=400)
        call("reject_integer_as_text", "east", "PATCH", "books/@amber", {"price":"45"}, expect=400)
        call("reject_boolean_as_integer", "east", "PATCH", "books/@amber", {"price":True}, expect=400)
        call("reject_required_null", "east", "PATCH", "books/@amber", {"title":None}, expect=400)
        exact = call("signed_64bit", "east", "PATCH", "books/@amber", {"price":(1 << 63)-1})
        verify(exact["price"] == (1 << 63)-1 and type(exact["price"]) is int, "64-bit integer was rounded")
        call("clear_optional_boolean", "east", "PATCH", "books/@amber", {"published":None})
        value = call("east_update", "east", "PATCH", "books/@amber", {"price":1350,"published":True})
        verify(value["price"] == 1350 and value["published"] is True, "Update did not apply")
        call("east_list_price", "east", "GET", "books?fields=id,price&limit=1&offset=0")
        verify(call("empty_page", "east", "GET", "books?limit=1&offset=1") == [], "Unexpected second page")
        call("west_delete", "west", "DELETE", "books/@blue")
        call("deleted_book", "west", "GET", "books/@blue", expect=404)
        verify(call("confirmed_east_books", "east", "GET", "books") == [value], "East stock changed unexpectedly")
    return ids, checks


def export(base, pid, key, dest=None, *, plan=False, supported=True):
    command = [sys.executable, "-B", str(EXPORT), "--url", base, "--project-id", pid]
    if plan:
        command.append("--plan")
    if dest:
        command.extend(["--out", str(dest)])
    result = subprocess.run(command, env={**clean_env(), "NEXUS_PROJECT_KEY":key}, capture_output=True, timeout=25)
    if supported:
        verify(result.returncode == 0, f"Export failed (exit {result.returncode})")
    else:
        verify(result.returncode != 0, "Unsupported or unauthorized export succeeded")
        if plan:
            verify(result.returncode == 2, "Expected preflight refusal exit 2")
    if plan:
        report = json.loads(result.stdout or result.stderr)
        verify(report["supported"] is supported, "Unexpected preflight decision")
        return report


def capture(core, release, work):
    with private_database_core(core) as src, ExitStack() as clients:
        def provision(label, filename):
            p = Project(src.base, src.admin, label)
            clients.callback(p.editor.close)
            clients.callback(p.deploy.close)
            p.provision(json.loads((EXAMPLES / filename).read_bytes()))
            p.editor.call("POST", p.path + "/freeze", {})
            return p

        p = provision("project-export", "publisher-project.json")
        pid = p.path.rsplit("/",1)[1]
        grants = {role:clients.enter_context(closing(p.issue("role:"+role))).token for role in ("east","west")}
        _, checks = exercise(src.base, p.path, grants)
        hidden = secrets.token_hex(24)
        p.editor.call("POST", p.data("books"), {"title":hidden, "price":4, "seller":"hidden", "note":hidden})
        plan = export(src.base, pid, p.editor.token, plan=True)
        export(src.base, pid, p.editor.token, release)
        files = inspect_bundle(release, [src.admin, p.editor.token, p.deploy.token, *grants.values(), hidden],
                               entrypoint="public/index.php")
        export(src.base, pid, grants["west"], work / "role-export", supported=False)
        verify(not (work / "role-export").exists(), "Partial bundle for a role credential")
        other = provision("unsupported-project", "inventory-reservation.json")
        bad = other.path.rsplit("/",1)[1]
        blocked = export(src.base, bad, other.editor.token, plan=True, supported=False)
        verify(any("workflow" in issue["path"] for issue in blocked["issues"]), "Workflow omission was not reported")
        output = work / "unsupported"
        export(src.base, bad, other.editor.token, output, supported=False)
        verify(not output.exists(), "Unsupported definition produced a partial bundle")
        export(src.base, bad, other.editor.token, release, supported=False)
        verify(files == inspect_bundle(release, [], entrypoint="public/index.php"), "Existing export changed")
    verify(src.process.poll() is not None, "Native API still running")
    with socket.socket() as probe:
        probe.settimeout(1)
        verify(probe.connect_ex(local_address(src.base)) != 0, "Native listener still accepting connections")
    verify(not subprocess.check_output([*local_docker(), "ps","--all","--quiet","--filter","id="+src.container]).strip(),
           "Source PostgreSQL still present")
    return pid, checks, plan, blocked, files, grants["west"]


@contextmanager
def gateway(php, app, env):
    bind = f"127.0.0.1:{loopback_port()}"
    proc = subprocess.Popen([php,"-S",bind,"-t","public","public/index.php"], cwd=app, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        base = "http://"+bind
        wait_ready(proc, base)
        yield base
    finally:
        stop(proc)


def run(args, work):
    pristine, app = work / "export", work / "runtime"
    pid, native, plan, blocked, files, old_token = capture(args.core, pristine, work)
    shutil.copytree(pristine, app)
    framework = install_laravel(args.php, args.composer, app, work / "composer-home", project=True)
    grants = {role:secrets.token_urlsafe(32) for role in ("east","west")}
    keys, db = work / "project-grants.json", work / "live.sqlite"
    private_json(keys, grants)
    env = {**clean_env(), "NEXUS_PROJECT_DB":str(db), "NEXUS_PROJECT_GRANTS_FILE":str(keys)}
    command = [args.php,"bin/init-project.php"]
    subprocess.run(command, check=True, cwd=app, env=env, stdout=subprocess.DEVNULL, timeout=15)
    path = "/v1/projects/"+pid
    with gateway(args.php, app, env) as base:
        ids, target = exercise(base, path, grants)
        for name in native:
            verify(native[name] == target[name], f"Native and detached outcomes differ for {name}: {native[name]} vs {target[name]}")
        refusal = {}
        with closing(Api(base, grants["east"])) as east:
            book = path + "/data/books/" + ids["amber"]
            original = east.call("GET", book)
            for name, value in (("If-Match", '"previous"'), ("Idempotency-Key", "checkout-test")):
                status, body = east.raw("PATCH", book, {"price":1}, {name:value})
                verify(status == 400 and json.loads(body)["error"]["code"] == "invalid_input",
                       f"Unsupported {name} was not refused")
                refusal[name] = status
            verify(east.call("GET", book) == original, "A rejected conditional write changed the book")
        with closing(Api(base, old_token)) as denied:
            verify(denied.raw("GET", path+"/data/books")[0] in (401,403), "Detached app accepted a source credential")
    verify(subprocess.run(command, cwd=app, env=env,capture_output=True,timeout=15).returncode != 0,
           "Initializer accepted the existing live database")
    with gateway(args.php, app, env) as base, closing(Api(base,grants["east"])) as east, closing(Api(base,grants["west"])) as west:
        saved = east.call("GET", path+"/data/books/"+ids["amber"])
        verify(saved["id"] == ids["amber"] and saved["price"] == 1350 and saved["published"] is True,
               "Detached restart lost the updated record")
        verify(west.call("GET",path+"/data/books")==[], "Deleted record reappeared")
    if args.example_out:
        publish_example(pristine, args.example_out)
    return {"status":"passed", "core_sha256":hashlib.sha256(Path(args.core).read_bytes()).hexdigest(),
            "definition_sha256":hashlib.sha256((EXAMPLES/"publisher-project.json").read_bytes()).hexdigest(),
            "framework":framework, "php":php_version(args.php), "exported_files_sha256":files,
            "source_process_and_database_removed":True, "source_data_and_credentials_excluded":True,
            "preflight":plan, "rejected_preflight":blocked, "unsupported_emitted_no_partial_output":True,
            "roles":["east","west"], "http_cases_compared":len(native), "normalized_http_outcomes":target,
            "restart_read_verified":True, "initializer_preserved_live_db":True,
            "unsupported_write_headers_refused_without_mutation":refusal}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("core","php","composer"):
        cli.add_argument("--"+name, type=executable, required=True)
    cli.add_argument("--example-out", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    verify(os.environ.get("COMPOSER_DISABLE_NETWORK") == "1" and os.environ.get("COMPOSER_CACHE_DIR"),
           "Supply a private populated Composer cache with COMPOSER_DISABLE_NETWORK=1")
    if args.example_out:
        verify(not os.path.lexists(args.example_out), "Use a fresh directory for the generated example")
    signal.signal(signal.SIGTERM, interrupt)
    started = datetime.now(timezone.utc).isoformat()
    with TemporaryDirectory(prefix="nx-project-export-") as temp:
        result = run(args, Path(temp))
    result.update(started_utc=started, completed_utc=datetime.now(timezone.utc).isoformat())
    encoded = json.dumps(result, indent=2)+"\n"
    if args.output:
        args.output.write_text(encoded)
    print(encoded, end="")
