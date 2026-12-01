#!/usr/bin/env python3
"""Export a frozen project's scoped, read-only catalog to Flask, PHP or Laravel."""
from __future__ import annotations

from contextlib import closing
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import tempfile

from export_flask import ExportError, NexusClient, NexusError, publish_directory, valid_project_id

TEMPLATES = Path(__file__).resolve().with_name("catalog")
PHP_TEMPLATES = TEMPLATES.with_name("php_catalog")
LARAVEL_TEMPLATES = TEMPLATES.with_name("laravel_catalog")
sys.path.insert(0, str(TEMPLATES))
import wire

NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_SNAPSHOT_BYTES = 8 << 20
MAX_ROWS = 2000
SNAPSHOT_MEMBERS = {"format", "project_id", "resource", "definition_version", "definition_digest", "fields", "rows"}
TARGET_NAMES = {"flask": "Flask", "php": "PHP", "laravel": "Laravel"}


def read_sources(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or
                (os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
            raise ExportError("Use a private regular source-credentials file owned by the operator (0600).")
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ExportError("Source-credentials file exceeds 64 KiB.")
    try:
        sources = wire.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ExportError("Invalid source-credentials JSON.") from exc
    if not isinstance(sources, dict) or not 1 <= len(sources) <= 8:
        raise ExportError("Supply one to eight named catalog sources.")
    for name, token in sources.items():
        if not NAME.fullmatch(name) or type(token) is not str or not re.fullmatch(r"[!-~]{1,4096}", token):
            raise ExportError("Expected a scope alias and a source bearer credential for each entry.")
    if len(set(sources.values())) != len(sources):
        raise ExportError("Each catalog source must have its own credential.")
    return sources


def parse_snapshot(raw, project_id, resource, *, expected_fence=None):
    if len(raw) > MAX_SNAPSHOT_BYTES:
        raise ExportError("Snapshot exceeds 8 MiB.")
    try:
        doc = wire.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ExportError("Invalid catalog snapshot JSON.") from exc
    if expected_fence is not None:
        generation, fence_id = expected_fence
        observed = doc.pop("write_fence", None) if isinstance(doc, dict) else None
        if (not isinstance(observed, dict) or observed.keys() != {"generation", "fence_id"}
                or type(observed["generation"]) is not wire.Number or observed["generation"] != str(generation)
                or type(observed["fence_id"]) is not str or observed["fence_id"] != fence_id):
            raise ExportError("Scoped stock snapshot does not match the active write fence generation and ID.")
    if (not isinstance(doc, dict) or doc.keys() != SNAPSHOT_MEMBERS or
            doc["format"] != "nexuscore.catalog-scope.v1" or type(doc["project_id"]) is not str or
            doc["project_id"] != project_id or doc["resource"] != resource):
        raise ExportError("Snapshot format, project or resource differs from the requested catalog.")
    version, digest = doc["definition_version"], doc["definition_digest"]
    if (type(version) is not wire.Number or not re.fullmatch(r"[1-9][0-9]{0,18}", version)
            or int(version) > (1 << 63) - 1 or type(digest) is not str or not DIGEST.fullmatch(digest)):
        raise ExportError("Snapshot has an invalid definition version or digest.")
    fields, rows = doc["fields"], doc["rows"]
    if (not isinstance(fields, list) or not 1 <= len(fields) <= 129 or fields[0] != "id" or
            any(type(f) is not str or not NAME.fullmatch(f) for f in fields) or len(set(fields)) != len(fields)):
        raise ExportError("Invalid snapshot field projection.")
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise ExportError("Snapshot exceeds the supported row count or has invalid rows.")
    names = set(fields)
    previous = ""
    for row in rows:
        if not isinstance(row, dict) or row.keys() != names:
            raise ExportError("Snapshot row differs from the authorized field projection.")
        entry = row["id"]
        if type(entry) is not str or not UUID.fullmatch(entry) or entry <= previous:
            raise ExportError("Expected unique row UUIDs in ascending order.")
        previous = entry
    return int(version), digest, fields, rows


def copy_runtime(stage, target):
    if target == "flask":
        templates = TEMPLATES
        files = ("app.py", "wire.py", "README.md")
        (stage / "requirements.txt").write_text("Flask==3.1.3\n", encoding="ascii")
    elif target == "php":
        templates = PHP_TEMPLATES
        files = ("public/index.php", "README.md")
    else:
        templates = LARAVEL_TEMPLATES
        files = ("composer.json", "composer.lock", "artisan", "bootstrap/app.php", "bootstrap/providers.php",
                 "config/cache.php", "routes/catalog.php", "app/Http/Controllers/CatalogController.php",
                 "public/index.php", "README.md")
        for directory in ("bootstrap/cache", "storage/framework/cache/data", "storage/framework/sessions",
                          "storage/framework/views", "storage/logs", "resources/views"):
            (stage / directory).mkdir(mode=0o700, parents=True, exist_ok=True)
    if target in ("php", "laravel"):
        shutil.copyfile(PHP_TEMPLATES / "catalog.php", stage / "catalog.php")
    for name in files:
        destination = stage / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(templates / name, destination)
    if target == "laravel":
        (stage / "artisan").chmod(0o700)


def export(url, project_id, resource, sources, destination, *, target="flask"):
    if target not in TARGET_NAMES:
        raise ExportError("Choose a supported catalog target.")
    valid_project_id(project_id)
    if not NAME.fullmatch(resource):
        raise ExportError("Expected a catalog resource name.")
    if os.path.lexists(destination):
        raise ExportError("Output already exists. Choose a new directory.")
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".nexus-catalog-") as temp:
        stage = Path(temp) / "project"
        stage.mkdir(mode=0o700)
        database = stage / "catalog.sqlite"
        revision = None
        scopes = {}
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE entries (scope TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL, "
                       "PRIMARY KEY (scope,id)) WITHOUT ROWID")
            for alias, token in sorted(sources.items()):
                client = NexusClient(url, project_id, token)
                try:
                    raw = client.catalog_snapshot(resource)
                except NexusError as exc:
                    details = exc.details if isinstance(exc.details, dict) else {}
                    error = details.get("error", details)
                    code = error.get("code") if isinstance(error, dict) else None
                    known = ("catalog_not_frozen", "catalog_unsupported_policy", "catalog_snapshot_limit",
                             "unauthorized", "forbidden", "rate_limited", "response_too_large")
                    category = code if code in known else "source_request_failed"
                    raise ExportError(f"Scope {alias} returned HTTP {exc.status} ({category}).") from None
                version, digest, fields, rows = parse_snapshot(raw, project_id, resource)
                if revision is not None and revision != (version, digest):
                    raise ExportError("Source definition changed between scopes. Retry against one frozen revision.")
                revision = version, digest
                scopes[alias] = fields
                db.executemany("INSERT INTO entries(scope,id,body) VALUES(?,?,?)",
                               ((alias, row["id"], wire.dumps(row)) for row in rows))
                del raw, rows
        os.chmod(database, 0o600)
        with database.open("rb") as stream:
            content_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        manifest = {"format": f"nexuscore.{target}-catalog.v1", "project_id": project_id, "resource": resource,
                    "definition_version": revision[0], "definition_digest": revision[1],
                    "scopes": scopes, "catalog_sha256": content_digest}
        (stage / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        copy_runtime(stage, target)
        publish_directory(stage, destination)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--target", choices=tuple(TARGET_NAMES), default="flask", help="generated runtime (default: flask)")
    cli.add_argument("--url", required=True, help="NexusCore origin (HTTPS or HTTP loopback)")
    cli.add_argument("--project-id", required=True, help="24 lowercase hexadecimal digits")
    cli.add_argument("--resource", required=True, help="one source resource")
    cli.add_argument("--sources-file", required=True, type=Path, help="private JSON mapping of aliases to scoped source credentials")
    cli.add_argument("--out", required=True, type=Path, help="new output directory in an existing parent")
    args = cli.parse_args(argv)
    try:
        export(args.url, args.project_id, args.resource, read_sources(args.sources_file), args.out, target=args.target)
    except (ExportError, NexusError) as exc:
        cli.exit(1, f"Catalog export failed: {exc}\n")
    except FileExistsError:
        cli.exit(1, "Catalog export failed: output already exists. Choose a new directory.\n")
    except (OSError, sqlite3.Error):
        cli.exit(1, "Catalog export failed: cannot read private configuration or write the catalog.\n")
    except (ValueError, RecursionError):
        cli.exit(1, "Catalog export failed: invalid source origin, credential or snapshot.\n")
    print(f"{TARGET_NAMES[args.target]} catalog exported.")


if __name__ == "__main__":
    main()
