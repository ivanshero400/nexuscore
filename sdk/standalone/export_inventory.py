#!/usr/bin/env python3
"""Export one frozen stock reservation workflow and its scoped opening balances to Laravel."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import tempfile

from export_catalog import LARAVEL_TEMPLATES, NAME, parse_snapshot, read_sources, wire
from export_flask import ExportError, NexusClient, NexusError, publish_directory, valid_project_id
from inventory_profile import compile_profile


INVENTORY_TEMPLATES = Path(__file__).resolve().with_name("laravel_inventory")
SHARED_FILES = ("composer.lock", "artisan", "bootstrap/providers.php", "config/cache.php")
INVENTORY_FILES = ("README.md", "inventory.php", "bin/init-inventory.php", "bootstrap/app.php", "routes/inventory.php",
                   "app/Http/Controllers/InventoryController.php", "public/index.php")
RUNTIME_DIRS = ("bootstrap/cache", "storage/framework/cache/data", "storage/framework/sessions",
                "storage/framework/views", "storage/logs", "resources/views")
SEED_SCHEMA = """
CREATE TABLE meta (
    dataset_id TEXT NOT NULL PRIMARY KEY CHECK(length(dataset_id) = 64)
) WITHOUT ROWID;

CREATE TABLE inventory (
    id TEXT NOT NULL PRIMARY KEY,
    scope TEXT NOT NULL,
    units INTEGER NOT NULL CHECK(typeof(units) = 'integer' AND units >= 0),
    UNIQUE(id, scope)
) WITHOUT ROWID;

CREATE TABLE reservations (
    id TEXT NOT NULL PRIMARY KEY,
    item_id TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK(typeof(quantity) = 'integer' AND quantity > 0),
    principal TEXT NOT NULL,
    scope TEXT NOT NULL,
    FOREIGN KEY(item_id, scope) REFERENCES inventory(id, scope),
    UNIQUE(id, item_id, quantity, principal, scope)
) WITHOUT ROWID;

CREATE TABLE receipts (
    principal TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    scope TEXT NOT NULL,
    item_id TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK(typeof(quantity) = 'integer' AND quantity > 0),
    reservation_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY(principal, idempotency_key),
    FOREIGN KEY(reservation_id, item_id, quantity, principal, scope)
        REFERENCES reservations(id, item_id, quantity, principal, scope)
) WITHOUT ROWID;
"""


def editor_schema(client):
    # Both deploy and editor keys can read the full schema. Listing key metadata is editor-only.
    client.keys()
    return client.schema()


def write_runtime(stage):
    for directory in RUNTIME_DIRS:
        (stage / directory).mkdir(mode=0o700, parents=True, exist_ok=True)
    for source, files in ((LARAVEL_TEMPLATES, SHARED_FILES), (INVENTORY_TEMPLATES, INVENTORY_FILES)):
        for name in files:
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / name, target)
    (stage / "artisan").chmod(0o700)
    (stage / "bin/init-inventory.php").chmod(0o700)
    # The Composer lock covers the root package name and dependency declarations.
    composer = json.loads((LARAVEL_TEMPLATES / "composer.json").read_text(encoding="utf-8"))
    composer["description"] = "Scoped inventory reservation service exported from NexusCore"
    (stage / "composer.json").write_text(json.dumps(composer, indent=4) + "\n", encoding="utf-8")


def scoped_units(rows, stock, scope):
    for row in rows:
        value = row[stock]
        if type(value) is not wire.Number or not re.fullmatch(r"0|[1-9][0-9]{0,18}", value):
            raise ExportError("The stock field must contain a nonnegative signed 64-bit integer.")
        units = int(value)
        if units > (1 << 63) - 1:
            raise ExportError("Opening stock exceeds the signed 64-bit range.")
        yield row["id"], scope, units


def export(url, project_id, workflow, editor_key, sources, destination):
    valid_project_id(project_id)
    if not NAME.fullmatch(workflow):
        raise ExportError("Invalid workflow name.")
    if not editor_key or editor_key in sources.values():
        raise ExportError("Supply a separate source project editor key in NEXUS_PROJECT_KEY.")
    if os.path.lexists(destination):
        raise ExportError("Output already exists. Choose a new directory.")

    editor = NexusClient(url, project_id, editor_key)
    schema = editor_schema(editor)
    profile = compile_profile(schema, project_id, workflow)
    revision = schema["version"], schema["digest"]
    dataset_id = secrets.token_hex(32)
    stock = profile["stock_field"]
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".nexus-inventory-") as tmp:
        stage = Path(tmp) / "project"
        stage.mkdir(mode=0o700)
        seed = stage / "seed.sqlite"
        with closing(sqlite3.connect(seed)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            db.executescript(SEED_SCHEMA)
            db.execute("INSERT INTO meta(dataset_id) VALUES(?)", (dataset_id,))
            for alias, key in sorted(sources.items()):
                raw = NexusClient(url, project_id, key).catalog_snapshot(profile["stock_resource"])
                version, digest, fields, rows = parse_snapshot(raw, project_id, profile["stock_resource"])
                if (version, digest) != revision:
                    raise ExportError("The stock snapshot differs from the selected frozen revision.")
                if fields != ["id", stock]:
                    raise ExportError("Each stock grant must select exactly the item ID and stock field.")
                try:
                    db.executemany("INSERT INTO inventory(id, scope, units) VALUES(?, ?, ?)", scoped_units(rows, stock, alias))
                except sqlite3.IntegrityError:
                    raise ExportError("Each stock item must occur in exactly one scope.") from None

        seed.chmod(0o400)
        with seed.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        manifest = {"format": "nexuscore.laravel-inventory.v1", "project_id": project_id,
                    "definition_version": revision[0], "definition_digest": revision[1], **profile,
                    "scopes": sorted(sources), "dataset_id": dataset_id, "seed_sha256": digest}
        manifest_path = stage / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        manifest_path.chmod(0o600)
        write_runtime(stage)
        if editor_schema(editor) != schema:
            raise ExportError("The source definition changed during capture. Retry against one frozen revision.")
        publish_directory(stage, destination)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--url", required=True, help="HTTPS or loopback NexusCore origin")
    cli.add_argument("--project-id", required=True)
    cli.add_argument("--workflow", required=True, help="frozen reservation workflow")
    cli.add_argument("--sources-file", type=Path, required=True, help="private JSON map of scope aliases to read credentials")
    cli.add_argument("--out", type=Path, required=True, help="new release directory")
    args = cli.parse_args(argv)
    try:
        export(args.url, args.project_id, args.workflow, os.getenv("NEXUS_PROJECT_KEY"),
               read_sources(args.sources_file), args.out)
    except ExportError as exc:
        cli.exit(1, f"Inventory export failed: {exc}\n")
    except NexusError as exc:
        cli.exit(1, f"Inventory export failed: source HTTP {exc.status}. Check source access and snapshot limits.\n")
    except FileExistsError:
        cli.exit(1, "Inventory export failed: output already exists. Choose a new directory.\n")
    except (OSError, sqlite3.Error):
        cli.exit(1, "Inventory export failed: could not read configuration or write the release.\n")
    except (ValueError, RecursionError):
        cli.exit(1, "Inventory export failed: invalid source, configuration, or snapshot.\n")
    print("Laravel inventory service exported.")


if __name__ == "__main__":
    main()
