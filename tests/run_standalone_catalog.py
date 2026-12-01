#!/usr/bin/env python3
"""Compare a frozen bookstore's scoped HTTP reads with an independent Flask catalog."""

import argparse
from contextlib import closing, contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import secrets
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
from uuid import uuid4

from local_client import Api, Project, local_address
from releases import verify
from restart import stop
from run_database_recovery import executable, interrupt, private_database_core
from run_queue_recovery import local_docker
from run_session_roles import member
from run_standalone_flask import clean_env, inspect_bundle


ROOT = Path(__file__).resolve().parents[1]
EXPORTER = ROOT / "sdk/standalone/export_catalog.py"
PUBLIC_FIELDS = ["id", "title", "price_minor"]
SELLER_FIELDS = [*PUBLIC_FIELDS, "published", "seller_note"]
SPEC = {
    "session_access": "assigned_role",
    "resources": [{"name": "books", "owner_field": "owner", "fields": [
        {"name": "owner", "type": "uuid", "required": True, "private": True},
        {"name": "title", "type": "text", "required": True},
        {"name": "price_minor", "type": "integer", "required": True},
        {"name": "published", "type": "boolean", "required": True},
        {"name": "seller_note", "type": "text"},
        {"name": "private_ledger_reference", "type": "text", "private": True},
    ]}],
    "policies": {
        "catalog": {"books": {"methods": ["GET"], "fields": PUBLIC_FIELDS[1:], "match": {"published": True}}},
        "seller": {"books": {"methods": ["GET"], "fields": SELLER_FIELDS[1:]}},
    },
}


def private_json(path, data):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
        json.dump(data, stream)


@contextmanager
def catalog_app(python, directory, key_file):
    launcher = ("from app import app\nfrom werkzeug.serving import make_server\n"
                "server=make_server('127.0.0.1',0,app)\nprint(server.server_port,flush=True)\nserver.serve_forever()")
    proc = subprocess.Popen([python, "-c", launcher], cwd=directory,
                            env={**clean_env(), "NEXUS_CATALOG_KEYS_FILE": str(key_file)},
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(proc.stdout, selectors.EVENT_READ)
            verify(ready.select(12), "Generated WSGI app did not announce its listener")
            port = proc.stdout.readline().strip()
            verify(port.isdigit() and 0 < int(port) <= 65535, "Generated catalog failed to start")
        yield "http://127.0.0.1:" + port.decode("ascii")
    finally:
        stop(proc)
        proc.stdout.close()


def export(origin, project, source_file, directory, *, success):
    result = subprocess.run([sys.executable, "-B", EXPORTER, "--url", origin, "--project-id", project,
                             "--resource", "books", "--sources-file", source_file, "--out", directory],
                            cwd=directory.parent, env=clean_env(), stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=40)
    verify((result.returncode == 0) == success, f"Unexpected catalog exporter exit {result.returncode}")
    verify(directory.exists() == success, "A failed export published a directory")


def prepare(project, fixture, accounts, mailbox):
    setup, process = fixture.start_passkey_replica([project.path.rsplit("/", 1)[1]], "https://localhost:9443", mailbox)
    members = {}
    tokens = {}
    for alias in ("seller_a", "seller_b"):
        owner, (client, _) = member(accounts, setup, mailbox, project, fixture.base)
        membership = project.editor.call("PUT", project.path + "/users/" + owner + "/role", {"role": "seller"})
        verify(membership == {"user_id": owner, "role": "seller"}, "Unexpected seller membership")
        members[alias] = owner
        tokens[alias] = client.token
    verify(members["seller_a"] != members["seller_b"], "Expected two distinct seller accounts")
    public = accounts.enter_context(closing(project.issue("role:catalog")))
    tokens["catalog"] = public.token

    books = {}
    excluded = [fixture.admin, project.editor.token, project.deploy.token, *tokens.values(), *members.values()]
    excluded_owner = str(uuid4())
    for alias, label, price, published in (
            ("seller_a", "Moon Atlas", 299, True), ("seller_a", "Night Draft", 450, False),
            ("seller_a", "North Wind", 500, True), ("seller_b", "Tide Tables", 899, True),
            ("seller_b", "Tide Draft", 950, False), ("seller_b", "East Wind", 9007199254740993, True),
            ("omitted", "Unlisted-" + secrets.token_hex(8), 100, False)):
        private_note = "private-ledger-" + secrets.token_hex(16)
        row = project.editor.call("POST", project.data("books"),
                                  {"owner": members.get(alias, excluded_owner), "title": label, "price_minor": price,
                                   "published": published, "seller_note": ("editorial " + label) if published else None,
                                   "private_ledger_reference": private_note})
        verify(row["private_ledger_reference"] == private_note and row["price_minor"] == price,
               "Source did not retain the private control or exact price")
        excluded.append(private_note)
        if alias == "omitted":
            excluded.extend([label, row["id"], excluded_owner])
        books[label] = (alias, row)
    return tokens, books, members, excluded, (setup, process)


def reads(base, project, keys, books, version=None):
    """Check both source and target against the editor's independently seeded row/field matrix."""
    summaries = {}
    calls = 0
    route = project + "/data/books"
    for alias, token in keys.items():
        visible = sorted((r for owner, r in books.values() if (r["published"] if alias == "catalog" else alias == owner)),
                         key=lambda r: r["id"])
        fields = PUBLIC_FIELDS if alias == "catalog" else SELLER_FIELDS
        expected = [{field: row[field] for field in fields} for row in visible]
        invisible = [r for _, r in books.values() if r["id"] not in {row["id"] for row in expected}]
        with closing(Api(base, token)) as client:
            def check(suffix, want, *, status=200, code=None):
                nonlocal calls
                actual, raw, headers = client.raw_with_headers("GET", route + suffix)
                verify(actual == status, f"{alias} GET returned {actual}, expected {status}")
                verify(headers.get_content_type() == "application/json", "Catalog read returned a non-JSON response")
                value = json.loads(raw)
                if code:
                    verify(value["error"]["code"] == code, f"{alias} returned the wrong error code")
                else:
                    verify(value == want, f"{alias} returned unexpected rows, fields or data types at {suffix}")
                if version is not None:
                    verify(headers.get("Nexus-Definition-Version") == (str(version) if actual == 200 else None),
                           "Unexpected exported revision header")
                    verify("no-store" in headers.get("Cache-Control", ""), "Private response caching is enabled")
                calls += 1

            check("", expected)
            check("?fields=id,title", [{k: row[k] for k in ("id", "title")} for row in expected])
            check("?sort=-id", list(reversed(expected)))
            for offset in range(0, len(expected) + 2, 2):
                check(f"?sort=id&limit=2&offset={offset}", expected[offset:offset + 2])
            for row in expected:
                check("/" + row["id"], row)
            check("/" + expected[0]["id"] + "?fields=title", {"title": expected[0]["title"]})
            for row in invisible:
                check("/" + row["id"], None, status=404, code="not_found")
            for query in ("?fields=private_ledger_reference", "?fields=owner", "?limit=0", "?fields=id,id"):
                check(query, None, status=400, code="invalid_input")
            if alias == "catalog":
                check("?fields=seller_note", None, status=400, code="invalid_input")
            summaries[alias] = {"book_titles": sorted(r["title"] for r in expected), "fields": fields,
                                "visible_rows": len(expected), "inaccessible_rows": len(invisible)}
    return {"scopes": summaries, "calls": calls}


def scoped_contract(project, tokens):
    path = "/catalog/books/snapshot"
    verify(path not in project.editor.call("GET", project.path + "/openapi")["paths"],
           "Editor OpenAPI advertised scoped snapshot access")
    for alias, token in tokens.items():
        with closing(Api(project.base, token)) as client:
            contract = client.call("GET", project.path + "/openapi")
        methods = contract["paths"].get(path, {})
        verify(set(methods) == {"get"}, "Frozen scope did not discover exactly one snapshot method")
        model = methods["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        props = model["properties"]
        verify(props["rows"]["items"] == {"$ref": "#/components/schemas/books"} and
               props["rows"]["maxItems"] == 2000, "Snapshot rows lack a bounded scoped contract")
        fields = PUBLIC_FIELDS if alias == "catalog" else SELLER_FIELDS
        verify(set(contract["components"]["schemas"]["books"]["properties"]) == set(fields),
               "Snapshot row schema does not match this principal's fields")


def source_offline(fixture, setup):
    for base, proc in ((fixture.base, fixture.process), setup):
        verify(proc.poll() is not None, "Source API is still running")
        with socket.socket() as sock:
            sock.settimeout(1)
            verify(sock.connect_ex(local_address(base)) != 0, "Source API still has an open listener")
    containers = subprocess.check_output([*local_docker(), "ps", "--all", "--quiet", "--filter",
                                         "id=" + fixture.container], timeout=10)
    verify(not containers.strip(), "Source database container was retained")


def run(core, python, example_out):
    # Publish the tested example by renaming it on the same filesystem after every check succeeds.
    if example_out and os.path.lexists(example_out):
        raise ValueError("Choose a new example directory")
    with tempfile.TemporaryDirectory(prefix="nexus-catalog-", dir=example_out.parent if example_out else None) as tmp:
        work = Path(tmp)
        mailbox = work / "mail"
        mailbox.mkdir(mode=0o700)
        artifact = work / "catalog"
        with private_database_core(core) as fixture, ExitStack() as stack:
            project = Project(fixture.base, fixture.admin, "export-bookstore")
            stack.callback(project.editor.close)
            stack.callback(project.deploy.close)
            project_id = project.path.rsplit("/", 1)[1]
            version = project.provision(SPEC)
            snapshot = project.path + "/catalog/books/snapshot"
            with closing(project.issue("role:catalog")) as draft_key:
                code = draft_key.call("GET", snapshot, expect=(409,))["error"]["code"]
                verify(code == "catalog_not_frozen", "Unexpected development snapshot error")
            frozen = project.editor.call("POST", project.path + "/freeze", {})
            verify(frozen["mode"] == "production" and frozen["version"] == version, "Source is not frozen")
            tokens, books, members, excluded, setup = prepare(project, fixture, stack, mailbox)
            source = reads(fixture.base, project.path, tokens, books)
            scoped_contract(project, tokens)
            for api in (project.editor, stack.enter_context(closing(project.issue("reader")))):
                verify(api.call("GET", snapshot, expect=(403,))["error"]["code"] == "forbidden",
                       "Bulk snapshot accepted a broad credential")
            source_file = work / "source-keys"
            private_json(source_file, tokens)
            export(fixture.base, project_id, source_file, artifact, success=True)
            files = inspect_bundle(artifact, excluded + ["private_ledger_reference"])
            digest = hashlib.sha256((artifact / "catalog.sqlite").read_bytes()).hexdigest()
            manifest = json.loads((artifact / "manifest.json").read_bytes())
            verify(manifest["format"] == "nexuscore.flask-catalog.v1" and manifest["project_id"] == project_id
                   and manifest["resource"] == "books" and manifest["definition_version"] == version
                   and manifest["definition_digest"] == frozen["digest"] and manifest["catalog_sha256"] == digest
                   and manifest["scopes"] == {"catalog": PUBLIC_FIELDS, "seller_a": SELLER_FIELDS,
                                             "seller_b": SELLER_FIELDS}, "Unexpected generated metadata or scope fields")
            project.editor.call("DELETE", project.path + "/users/" + members["seller_a"] + "/role")
            with closing(Api(fixture.base, tokens["seller_a"])) as removed:
                removed.call("GET", snapshot, expect=(403,))
            export(fixture.base, project_id, source_file, work / "revoked", success=False)
            source_file.unlink()

        source_offline(fixture, setup)
        runtime_keys = {alias: secrets.token_urlsafe(32) for alias in tokens}
        live_keys = work / "live-keys"
        private_json(live_keys, runtime_keys)
        route = project.data("books")
        with catalog_app(python, artifact, live_keys) as base:
            detached = reads(base, project.path, runtime_keys, books, version)
            verify(source == detached, "Source and standalone catalog evidence disagreed")
            with closing(Api(base)) as unknown, closing(Api(base, tokens["catalog"])) as old, \
                    closing(Api(base, runtime_keys["catalog"])) as catalog:
                unknown.call("GET", route, expect=(401,))
                old.call("GET", route, expect=(403,))
                catalog.call("GET", route + "?scope=seller_a", expect=(400,))
                catalog.call("POST", route, {"title": "Write control"}, expect=(405,))
                other = project_id[:-1] + ("1" if project_id[-1] != "1" else "2")
                catalog.call("GET", f"/v1/projects/{other}/data/books", expect=(403,))

        rotated = {**runtime_keys, "seller_a": secrets.token_urlsafe(32)}
        rotated_file = work / "rotated-keys"
        private_json(rotated_file, rotated)
        with catalog_app(python, artifact, rotated_file) as base:
            restarted = reads(base, project.path, rotated, books, version)
            verify(restarted == source, "Restart changed the projected data")
            with closing(Api(base, runtime_keys["seller_a"])) as old:
                old.call("GET", route, expect=(403,))

        verify(inspect_bundle(artifact, [*excluded, *runtime_keys.values(), *rotated.values()]) == files,
               "Standalone runtime modified its exported bundle")
        report = {"result": "passed", "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
                  "source_mode": frozen["mode"], "definition_version": version, "source_rows": len(books),
                  "scoped_openapi_roles_checked": sorted(tokens), "editor_openapi_omits_snapshot": True,
                  "source": source, "after_source_shutdown": detached["calls"], "after_restart": restarted["calls"],
                  "source_apis_stopped": 2, "source_database_removed": True, "source_assigned_role_sellers": 2,
                  "revoked_source_seller_reexport_refused": True, "original_export_available_after_source_revocation": True,
                  "previous_standalone_seller_key_after_rotation_http": 403, "standalone_write_http": 405,
                  "source_private_and_unscoped_data_excluded": True, "generated_files_sha256": files}
        evidence = fixture.serialize_report(report)
        if example_out:
            sys.path.insert(0, str(ROOT / "sdk/standalone"))
            from export_flask import publish_directory
            publish_directory(artifact, example_out)
        return evidence


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--core", type=executable, required=True)
    cli.add_argument("--python", type=os.path.abspath, required=True, help="Flask virtual environment interpreter")
    cli.add_argument("--example-out", type=Path, help="publish the tested synthetic catalog to a new directory")
    cli.add_argument("--output", type=Path)
    opts = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(opts.core, opts.python, opts.example_out.absolute() if opts.example_out else None)
    if opts.output:
        opts.output.write_text(result, encoding="utf-8")
    print(result, end="")
