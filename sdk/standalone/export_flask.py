#!/usr/bin/env python3
"""Export selected pure functions from a frozen NexusCore project to Flask."""
from __future__ import annotations

import argparse
import ctypes
import errno
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile

HERE = Path(__file__).resolve().parent
TEMPLATES = HERE / "flask"
sys.path.insert(0, str(TEMPLATES))
sys.path.insert(0, str(HERE.parent / "python"))

from formula import FormulaError, compile_formula
from nexuscore import NexusClient, NexusError


class ExportError(ValueError):
    """Operator-facing error whose message contains no schema or credentials."""


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ExportError("Saved schema contains duplicate JSON keys.")
        result[key] = value
    return result


def invalid_number(_):
    raise ExportError("Saved schema contains a non-JSON numeric constant.")


def read_schema(path):
    limit = 4 * 1024 * 1024
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ExportError("Saved schema must be a regular file.")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ExportError("Saved schema exceeds 4 MiB.")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=invalid_number)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ExportError("Saved schema must be a UTF-8 JSON object.") from exc


def valid_project_id(project_id):
    if not re.fullmatch(r"[0-9a-f]{24}", project_id):
        raise ExportError("Expected a NexusCore project ID (24 lowercase hexadecimal digits).")
    return project_id


def manifest_from(schema, project_id, names):
    valid_project_id(project_id)
    if not isinstance(schema, dict) or schema.get("mode") != "production":
        raise ExportError("Export requires a frozen production schema response.")
    for identity_field in ("project_id", "id"):
        if identity_field in schema and schema[identity_field] != project_id:
            raise ExportError("Schema project ID differs from the requested project.")
    version, digest = schema.get("version"), schema.get("digest")
    if type(version) is not int or not 1 <= version <= (1 << 63) - 1:
        raise ExportError("Schema has an invalid definition version.")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ExportError("Schema has an invalid SHA-256 definition digest.")
    spec = schema.get("spec")
    functions = spec.get("functions") if isinstance(spec, dict) else None
    if not isinstance(functions, dict):
        raise ExportError("Fetch the full project schema with a credential that can read functions.")
    if not 1 <= len(names) <= 8 or len(names) != len(set(names)):
        raise ExportError("Select one to eight distinct functions.")
    selected = {}
    for name in names:
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", name):
            raise ExportError("Invalid function name.")
        if name not in functions:
            raise ExportError(f"Selected function '{name}' does not exist in this schema.")
        definition = functions[name]
        if not isinstance(definition, dict) or set(definition) != {"arity", "expression"}:
            raise ExportError(f"Function '{name}' requires an expression-only definition with arity.")
        try:
            compile_formula(definition["expression"], definition["arity"])
        except FormulaError as exc:
            raise ExportError(f"Function '{name}' rejected ({exc.code}).") from None
        selected[name] = {"arity": definition["arity"], "expression": definition["expression"]}
    return {"format": "nexuscore.flask-functions.v1", "project_id": project_id,
            "definition_version": version, "definition_digest": digest, "functions": selected}


def publish_directory(source, destination):
    # POSIX rename() replaces existing empty directories. Exclusivity must be
    # enforced by the same syscall that publishes the completed directory.
    if os.name == "nt":
        os.rename(source, destination)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(destination)
    if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        result = libc.renamex_np(src, dst, 4)  # RENAME_EXCL
    else:
        raise ExportError("This platform lacks atomic exclusive directory publication.")
    if result != 0:
        code = ctypes.get_errno()
        if code in (errno.EEXIST, errno.ENOTEMPTY):
            raise FileExistsError("Output already exists.")
        raise OSError(code, os.strerror(code))


def write_export(manifest, destination):
    if os.path.lexists(destination):
        raise ExportError("Output already exists. Choose a new directory.")
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".nexus-flask-") as temp:
        staged = Path(temp) / "project"
        staged.mkdir(mode=0o700)
        for filename in ("app.py", "formula.py", "README.md"):
            shutil.copyfile(TEMPLATES / filename, staged / filename)
        (staged / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=True, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        (staged / "requirements.txt").write_text("Flask==3.1.3\n", encoding="ascii")
        publish_directory(staged, destination)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--url", help="NexusCore origin (HTTPS or HTTP loopback), using NEXUS_PROJECT_KEY")
    source.add_argument("--schema", type=Path, help="trusted full /schema JSON response; its declared digest is metadata, not signature verification")
    parser.add_argument("--project-id", required=True,
                        help="origin project ID; for saved responses without an ID this is your assertion")
    parser.add_argument("--function", dest="functions", action="append", required=True, metavar="NAME",
                        help="expression function to export (repeat for additional functions)")
    parser.add_argument("--out", type=Path, required=True, help="new directory in an existing parent")
    args = parser.parse_args(argv)
    try:
        if args.url is not None:
            project_id = valid_project_id(args.project_id)
            key = os.getenv("NEXUS_PROJECT_KEY")
            if not key:
                raise ExportError("Set NEXUS_PROJECT_KEY to a project editor credential.")
            try:
                client = NexusClient(args.url, project_id, key)
            except ValueError:
                raise ExportError("Invalid credential or origin. Use HTTPS or loopback HTTP.") from None
            schema = client.schema()
        else:
            schema = read_schema(args.schema)
        manifest = manifest_from(schema, args.project_id, args.functions)
        write_export(manifest, args.out)
    except (ExportError, NexusError) as exc:
        parser.exit(1, f"Export failed: {exc}\n")
    except FileExistsError:
        parser.exit(1, "Export failed: output already exists. Choose a new directory.\n")
    except OSError as exc:
        parser.exit(1, f"Export failed: filesystem operation failed (errno {exc.errno}).\n")
    except (ValueError, RecursionError):
        parser.exit(1, "Export failed: invalid schema response.\n")
    print("Flask project exported.")


if __name__ == "__main__":
    main()
