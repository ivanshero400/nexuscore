#!/usr/bin/env python3
"""Plan or generate an independent Laravel backend from a frozen project's declared schema and role policies."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

from export_catalog import LARAVEL_TEMPLATES
from export_flask import ExportError, NexusClient, NexusError, publish_directory, valid_project_id
from export_inventory import RUNTIME_DIRS, SHARED_FILES, editor_schema
from project_profile import compile_profile, preflight
from project_schema import render_schema


MAX_MANIFEST_BYTES = 8 << 20  # Same bound as the generated HTTP runtime.
TEMPLATES = Path(__file__).with_name("laravel_project")
PROJECT_FILES = ("README.md", "project.php", "related.php", "query_cursor.php", "bootstrap/app.php", "public/index.php", "routes/project.php",
                 "app/Http/Controllers/ProjectController.php", "bin/init-project.php")


def compile_application(schema, project_id):
    manifest = {"format": "nexuscore.laravel-project.v1", "project_id": project_id,
                "definition_version": schema["version"], "definition_digest": schema["digest"],
                "spec": schema["spec"], "profile": compile_profile(schema, project_id)}
    sql = render_schema(manifest).encode("utf-8")
    manifest["migration_sha256"] = hashlib.sha256(sql).hexdigest()
    raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    return sql, raw.encode("utf-8")


def write_application(stage, sql, manifest_bytes):
    for folder in RUNTIME_DIRS:
        (stage / folder).mkdir(mode=0o700, parents=True, exist_ok=True)
    for template, files in ((LARAVEL_TEMPLATES, SHARED_FILES), (TEMPLATES, PROJECT_FILES)):
        for name in files:
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(template / name, dest)
    (stage / "artisan").chmod(0o700)
    composer = json.loads((LARAVEL_TEMPLATES / "composer.json").read_bytes())
    composer["description"] = "Independent Laravel resource API generated from a frozen NexusCore definition"
    (stage / "composer.json").write_text(json.dumps(composer, indent=4) + "\n", encoding="utf-8")

    migration = stage / "database/migrations/001_initial.sql"
    migration.parent.mkdir(parents=True)
    migration.write_bytes(sql)
    (stage / "manifest.json").write_bytes(manifest_bytes)


def export(url, project_id, editor_token, destination=None):
    valid_project_id(project_id)
    if not editor_token:
        raise ExportError("Set NEXUS_PROJECT_KEY to the private source editor credential.")
    if destination is not None:
        destination = Path(destination).absolute()
        if os.path.lexists(destination):
            raise FileExistsError()
    client = NexusClient(url, project_id, editor_token)
    schema = editor_schema(client)
    report = preflight(schema, project_id)
    if not report["supported"]:
        return report
    sql, manifest_bytes = compile_application(schema, project_id)
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        return {**report, "supported": False, "issues": [
            {"path": "/spec", "code": "manifest_too_large",
             "message": "The generated definition exceeds the runtime manifest size limit."}]}
    if destination is None:
        return report
    with tempfile.TemporaryDirectory(prefix=".nexus-project-", dir=destination.parent) as folder:
        stage = Path(folder) / "project"
        stage.mkdir(mode=0o700)
        write_application(stage, sql, manifest_bytes)
        if editor_schema(client) != schema:
            raise ExportError("The source definition changed during export. Repeat against the intended revision.")
        publish_directory(stage, destination)
    return {**report, "status": "exported"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--url", required=True, help="HTTPS or loopback source origin")
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--target", choices=["laravel"], default="laravel")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--plan", action="store_true", help="report compatibility without writing files")
    action.add_argument("--out", type=Path, help="new destination for an empty independent installation")
    args = parser.parse_args(argv)
    try:
        report = export(args.url, args.project_id, os.getenv("NEXUS_PROJECT_KEY"), args.out)
    except FileExistsError:
        code, message = "destination_exists", "Choose an unused output directory."
    except NexusError as exc:
        code, message = "source_unavailable", f"Source returned HTTP {exc.status}. Check the origin and editor grant."
    except ExportError as exc:
        code, message = "export_refused", str(exc)
    except (OSError, ValueError, RecursionError):
        code, message = "export_failed", "Check the source configuration and destination filesystem."
    else:
        print(json.dumps(report, ensure_ascii=True, allow_nan=False))
        return 0 if report["supported"] else 2
    print(json.dumps({"error": {"code": code, "message": message}}), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
