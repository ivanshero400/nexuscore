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
from laravel_inventory.bin import ledger_verify


INVENTORY_TEMPLATES = Path(__file__).resolve().with_name("laravel_inventory")
FENCE_ID = re.compile(r"[0-9a-f]{32}")
SHARED_FILES = ("composer.lock", "artisan", "bootstrap/providers.php", "config/cache.php")
INVENTORY_FILES = ("README.md", "inventory.php", "bin/init-inventory.php", "bin/migrate-inventory.py",
                   "bin/ledger_backup.py", "bin/ledger_verify.py", "bin/inventory-schema-v1.sql",
                   "bootstrap/app.php", "routes/inventory.php", "app/Http/Controllers/InventoryController.php",
                   "public/index.php")
RUNTIME_DIRS = ("bootstrap/cache", "storage/framework/cache/data", "storage/framework/sessions",
                "storage/framework/views", "storage/logs", "resources/views")
SEED_SCHEMA = (INVENTORY_TEMPLATES / "bin/inventory-schema-v1.sql").read_text(encoding="utf-8")


def editor_schema(client):
    # Both deploy and editor keys can read the full schema. Listing key metadata is editor-only.
    client.keys()
    return client.schema()


def state_generation(state):
    if not isinstance(state, dict) or type(state.get("active")) is not bool:
        raise ExportError("Invalid source write fence state.")
    generation = state.get("generation")
    if type(generation) is not int or not 0 <= generation < 1 << 63:
        raise ExportError("Invalid source write fence generation.")
    fence_id = state.get("fence_id")
    if (not isinstance(fence_id, str)
            or (state["active"] and not FENCE_ID.fullmatch(fence_id))
            or (not state["active"] and fence_id != "")):
        raise ExportError("Invalid source write fence ID.")
    return generation


def require_active_fence(state, generation, fence_id, revision):
    if (state_generation(state) != generation or not state["active"] or state["fence_id"] != fence_id
            or type(state.get("definition_version")) is not int
            or (state["definition_version"], state.get("definition_digest")) != revision):
        raise ExportError("The active write fence must match the selected generation, fence ID and frozen revision.")


def capture_fence(editor, revision, acquire, generation, fence_id):
    state = editor.write_fence()
    if acquire:
        current = state_generation(state)
        if state["active"]:
            raise ExportError("The source is already fenced. Confirm the handoff before selecting its generation and ID.")
        state = editor.set_write_fence(current, True, *revision)
        generation = current + 1
        fence_id = state.get("fence_id") if isinstance(state, dict) else None
    require_active_fence(state, generation, fence_id, revision)
    return generation, fence_id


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


def export(url, project_id, workflow, editor_key, sources, destination, *, acquire_fence=False,
           fence_generation=None, fence_id=None, previous_handoff=None):
    valid_project_id(project_id)
    if not NAME.fullmatch(workflow):
        raise ExportError("Invalid workflow name.")
    if not editor_key or editor_key in sources.values():
        raise ExportError("Supply a separate source project editor key in NEXUS_PROJECT_KEY.")
    if os.path.lexists(destination):
        raise ExportError("Output already exists. Choose a new directory.")
    if type(acquire_fence) is not bool or (acquire_fence and (fence_generation is not None or fence_id is not None)):
        raise ExportError("Choose one write fence mode.")
    if (fence_generation is None) != (fence_id is None):
        raise ExportError("Resuming requires both --fence-generation and --fence-id.")
    if fence_generation is not None and (type(fence_generation) is not int or not 1 <= fence_generation < 1 << 63):
        raise ExportError("Expected a positive signed 64-bit fence generation.")
    if fence_id is not None and (not isinstance(fence_id, str) or not FENCE_ID.fullmatch(fence_id)):
        raise ExportError("Expected a 32-digit lowercase hexadecimal fence ID.")

    predecessor = None
    if previous_handoff is not None:
        if acquire_fence or fence_generation is None:
            raise ExportError("Use --previous-handoff with the successor's --fence-generation and --fence-id.")
        try:
            predecessor = ledger_verify.read_metadata(previous_handoff)
            ledger_verify.validate_handoff(predecessor)
        except (ValueError, RecursionError):
            raise ExportError("Invalid predecessor handoff receipt.") from None
        if (predecessor["project_id"] != project_id or predecessor["generation"] + 1 != fence_generation
                or predecessor["fence_id"] == fence_id):
            raise ExportError("The predecessor receipt must identify this project's immediately preceding acquisition.")

    editor = NexusClient(url, project_id, editor_key)
    schema = editor_schema(editor)
    profile = compile_profile(schema, project_id, workflow)
    revision = schema["version"], schema["digest"]
    dataset_id = secrets.token_hex(32)
    stock = profile["stock_field"]
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".nexus-inventory-") as tmp:
        stage = Path(tmp) / "project"
        stage.mkdir(mode=0o700)
        write_runtime(stage)
        expected_fence = None
        if acquire_fence or fence_generation is not None:
            fence_generation, fence_id = capture_fence(editor, revision, acquire_fence, fence_generation, fence_id)
            expected_fence = fence_generation, fence_id
        seed = stage / "seed.sqlite"
        with closing(sqlite3.connect(seed)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            db.executescript(SEED_SCHEMA)
            db.execute("INSERT INTO meta(dataset_id) VALUES(?)", (dataset_id,))
            for alias, key in sorted(sources.items()):
                client = NexusClient(url, project_id, key)
                raw = client.catalog_snapshot(profile["stock_resource"], fence_generation=fence_generation, fence_id=fence_id)
                version, digest, fields, rows = parse_snapshot(raw, project_id, profile["stock_resource"],
                                                              expected_fence=expected_fence)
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
        if fence_generation is not None:
            handoff = {key: manifest[key] for key in ("project_id", "definition_version", "definition_digest",
                                                        "dataset_id", "seed_sha256")}
            handoff.update(format="nexuscore.inventory-handoff.v1", generation=fence_generation, fence_id=fence_id)
            if predecessor is not None:
                handoff.update(format="nexuscore.inventory-handoff.v2", continuity=editor.write_fence_continuity())
                try:
                    ledger_verify.validate_handoff(handoff)
                    ledger_verify.check_guarded_pair(predecessor, handoff)
                except ValueError:
                    raise ExportError("The native transition receipt must match both guarded acquisitions.") from None
                if predecessor["dataset_id"] == dataset_id:
                    raise ExportError("The successor release requires a new dataset ID.")
            handoff_path = stage / "handoff.json"
            handoff_path.write_text(json.dumps(handoff, sort_keys=True, indent=2) + "\n", encoding="utf-8")
            handoff_path.chmod(0o600)
        if editor_schema(editor) != schema:
            raise ExportError("The source definition changed during capture. Retry against one frozen revision.")
        if fence_generation is not None:
            require_active_fence(editor.write_fence(), fence_generation, fence_id, revision)
        publish_directory(stage, destination)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--url", required=True, help="HTTPS or loopback NexusCore origin")
    cli.add_argument("--project-id", required=True)
    cli.add_argument("--workflow", required=True, help="frozen reservation workflow")
    cli.add_argument("--sources-file", type=Path, required=True, help="private JSON map of scope aliases to read credentials")
    cli.add_argument("--out", type=Path, required=True, help="new release directory")
    fence = cli.add_mutually_exclusive_group()
    fence.add_argument("--acquire-fence", action="store_true",
                       help="drain and stop project record and definition writes before capture and leave the fence active")
    fence.add_argument("--fence-generation", type=int, metavar="N",
                       help="resume under an existing active generation, together with --fence-id")
    cli.add_argument("--fence-id", metavar="ID", help="ID of the active write fence for --fence-generation")
    cli.add_argument("--previous-handoff", type=Path, metavar="FILE",
                     help="verify an immediately preceding guarded release's handoff.json against the signed transition")
    args = cli.parse_args(argv)
    try:
        export(args.url, args.project_id, args.workflow, os.getenv("NEXUS_PROJECT_KEY"),
               read_sources(args.sources_file), args.out, acquire_fence=args.acquire_fence,
               fence_generation=args.fence_generation, fence_id=args.fence_id, previous_handoff=args.previous_handoff)
    except ExportError as exc:
        error = str(exc)
    except NexusError as exc:
        error = f"Source HTTP {exc.status}. Check source access, write fence state and snapshot limits."
    except FileExistsError:
        error = "Output already exists. Choose a new directory."
    except (OSError, sqlite3.Error):
        error = "Could not read configuration or write the release."
    except (ValueError, RecursionError):
        error = "Invalid source, configuration, or snapshot."
    else:
        print("Laravel inventory service exported.")
        return
    if args.acquire_fence or args.fence_generation is not None:
        error += " Read the project's /write-fence status before resuming with --fence-generation and --fence-id."
    cli.exit(1, f"Inventory export failed: {error}\n")


if __name__ == "__main__":
    main()
