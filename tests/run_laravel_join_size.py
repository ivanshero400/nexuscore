#!/usr/bin/env python3
"""Check the complete-page size limit for repeated publisher joins on a private, detached export."""

import argparse
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
from tempfile import TemporaryDirectory

from local_client import Api, Project
from php_catalog_fixture import install_laravel
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_laravel_project_export import export
from run_laravel_project_isolation import gateway, make_db
from run_laravel_project_relations import SPEC_FILE
from run_standalone_catalog import private_json


NAME = "N" * 60000
BOOKS = 71
NEAR = 69
OVER = 70


def seed(path, catalog, east):
    publisher = catalog.call("POST", path + "/data/publishers", {"name": NAME})["id"]
    ids = []
    for i in range(BOOKS):
        book = east.call("POST", path + "/data/books",
                         {"title": f"Size fixture {i}", "publisher_id": publisher, "distributor_id": publisher})
        ids.append(book["id"])
    verify(len(set(ids)) == BOOKS, "The setup did not create distinct books")
    return publisher, sorted(ids)


def peak_rss(pid):
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            _, size, units = line.split()
            verify(units == "kB", "Unexpected Linux high-water RSS units")
            return int(size) * 1024
    raise AssertionError("Cannot read the server's process high-water RSS")


def check(east, pid, path, publisher, book_ids):
    query = path + "/query"
    refs = ("publisher_id", "distributor_id")
    expanded = {"resource": "books", "fields": ["id"],
                "include": [{"via": via, "fields": ["name"]} for via in refs]}
    start_peak = peak_rss(pid)
    status, error = east.raw("POST", query, {**expanded, "limit": OVER})
    refusal_peak = peak_rss(pid)
    body = json.loads(error)
    verify(status == 413 and set(body) == {"error"} and body["error"]["code"] == "query_page_too_large"
           and len(error) < 2048, "Expected a complete size refusal without rows or a cursor")

    def page(body, count, expected_ids):
        status, wire = east.raw("POST", query, body)
        verify(status == 200, f"Expected successful page for {count} records, got {status}")
        result = json.loads(wire)
        items = result["items"]
        verify([item["data"] for item in items] == [{"id": uid} for uid in expected_ids],
               "The successful response changed IDs, projections or ordering")
        field = body["include"][0]["fields"][0]
        expected = {via: {field: NAME if field == "name" else publisher} for via in refs}
        verify(len(items) == count and all(item["related"] == expected for item in items),
               "The successful page truncated or altered related data")
        return len(wire), result.get("next_cursor")

    near_bytes, cursor = page({**expanded, "limit": NEAR}, NEAR, book_ids[:NEAR])
    verify(isinstance(cursor, str) and cursor, "Missing continuation for smaller complete page")
    final_bytes, tail = page({**expanded, "limit": NEAR, "cursor": cursor}, BOOKS - NEAR, book_ids[NEAR:])
    verify(tail is None, "Unexpected continuation after all books")
    narrow = {**expanded, "include": [{"via": via, "fields": ["id"]} for via in refs], "limit": BOOKS}
    narrow_bytes, tail = page(narrow, BOOKS, book_ids)
    verify(tail is None, "Narrow projection omitted some books")
    return {"rejected_page_limit": OVER, "http": status, "code": body["error"]["code"],
            "error_wire_bytes": len(error), "accepted_page_limit": NEAR, "first_page_wire_bytes": near_bytes,
            "continued_page_rows": BOOKS - NEAR, "continued_page_wire_bytes": final_bytes,
            "narrow_projection_rows": BOOKS, "narrow_projection_wire_bytes": narrow_bytes,
            "process_peak_rss_bytes_before": start_peak, "process_peak_rss_bytes_after_rejection": refusal_peak,
            "process_peak_rss_bytes_after_accepted_pages": peak_rss(pid)}


def run(args, work):
    verify(os.getenv("COMPOSER_DISABLE_NETWORK") == "1" and os.getenv("COMPOSER_CACHE_DIR"),
           "Use the private populated Composer cache with networking disabled")
    app = work / "release"
    with private_database_core(args.core) as src, ExitStack() as stack:
        project = Project(src.base, src.admin, "joined-size")
        stack.callback(project.editor.close)
        stack.callback(project.deploy.close)
        project.provision(json.loads(SPEC_FILE.read_bytes()))
        frozen = project.editor.call("POST", project.path + "/freeze", {})
        path = project.path
        export(src.base, path.rsplit("/", 1)[1], project.editor.token, app)
        catalog = stack.enter_context(closing(project.issue("role:catalog")))
        east = stack.enter_context(closing(project.issue("role:east")))
        publisher, ids = seed(path, catalog, east)
        native = check(east, src.process.pid, path, publisher, ids)
    framework = install_laravel(args.php, args.composer, app, work / "composer-home", project=True)
    db, grants = work / "project.sqlite", work / "grants.json"
    make_db(args.php, app, db)
    keys = {role: secrets.token_urlsafe(32) for role in ("catalog", "east")}
    private_json(grants, keys)
    with gateway(args.php, app, db, grants) as (base, _), closing(Api(base, keys["catalog"])) as catalog, \
            closing(Api(base, keys["east"])) as east:
        publisher, ids = seed(path, catalog, east)
    with gateway(args.php, app, db, grants) as (base, pid), closing(Api(base, keys["east"])) as east:
        detached = check(east, pid, path, publisher, ids)
    return {"status": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
            "core_sha256": hashlib.sha256(Path(args.core).read_bytes()).hexdigest(),
            "definition_digest": frozen["digest"], "framework": framework, "book_count": BOOKS,
            "publisher_name_bytes": len(NAME), "projected_parent_names_per_book": 2,
            "native": native, "detached": detached}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "php", "composer"):
        cli.add_argument("--" + name, required=True, type=executable)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    with TemporaryDirectory(prefix="nexus-joined-size-") as directory:
        result = json.dumps(run(args, Path(directory)), indent=2) + "\n"
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
