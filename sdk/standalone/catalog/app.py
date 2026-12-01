"""WSGI application serving one immutable, scoped NexusCore catalog snapshot."""

from collections import OrderedDict
from contextlib import closing
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import weakref

from flask import Flask, Response, jsonify, request
from werkzeug.exceptions import HTTPException

import wire


NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")
UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
BEARER = re.compile(r"[A-Za-z0-9._~+/=-]{32,128}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def unique_members(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate configuration member")
        result[name] = value
    return result


def read_config(path, private=False):
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        mode = os.fstat(source.fileno()).st_mode
        if not stat.S_ISREG(mode) or (private and os.name == "posix" and mode & 0o077):
            raise ValueError("Invalid configuration file or permissions")
        data = source.read(65537)
    if len(data) > 65536:
        raise ValueError("Configuration file is too large")
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique_members)


def load_manifest(directory):
    try:
        info = read_config(directory / "manifest.json")
        if (not isinstance(info, dict) or set(info) != {
                "format", "project_id", "resource", "definition_version", "definition_digest", "catalog_sha256", "scopes"}
                or info["format"] != "nexuscore.flask-catalog.v1"
                or not re.fullmatch(r"[0-9a-f]{24}", info["project_id"])
                or not NAME.fullmatch(info["resource"])
                or type(info["definition_version"]) is not int
                or not 1 <= info["definition_version"] < 1 << 63
                or not DIGEST.fullmatch(info["definition_digest"]) or not DIGEST.fullmatch(info["catalog_sha256"])):
            raise ValueError
        scopes = info["scopes"]
        if not isinstance(scopes, dict) or not 1 <= len(scopes) <= 8:
            raise ValueError
        for alias, fields in scopes.items():
            if (not NAME.fullmatch(alias) or not isinstance(fields, list) or not 1 <= len(fields) <= 129
                    or "id" not in fields or not all(isinstance(field, str) and NAME.fullmatch(field) for field in fields)
                    or len(set(fields)) != len(fields)):
                raise ValueError
        return info
    except (OSError, ValueError, TypeError, RecursionError):
        raise RuntimeError("Invalid generated catalog manifest.") from None


def load_keys(scopes):
    path = os.environ.get("NEXUS_CATALOG_KEYS_FILE")
    if not path:
        return {}
    try:
        config = read_config(path, private=True)
        if not isinstance(config, dict) or not config.keys() <= scopes.keys():
            raise ValueError
        keys = {}
        for alias, token in config.items():
            if not isinstance(token, str) or not BEARER.fullmatch(token):
                raise ValueError
            digest = hashlib.sha256(token.encode("ascii")).digest()
            if digest in keys.values():
                raise ValueError
            keys[alias] = digest
        return keys
    except (OSError, ValueError, RecursionError):
        raise RuntimeError("Invalid catalog keys file. Check its format and permissions.") from None


def open_verified_catalog(path, expected):
    # Keep the verified DB connection open. A directory replacement cannot
    # switch rows underneath the manifest/keys already loaded in this process.
    db = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as data:
            identity = os.fstat(data.fileno())
            if not stat.S_ISREG(identity.st_mode):
                raise ValueError
            digest = hashlib.file_digest(data, "sha256").hexdigest()
            if not hmac.compare_digest(digest, expected):
                raise ValueError
            db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, check_same_thread=False)
            db.execute("PRAGMA trusted_schema = OFF")
            db.execute("PRAGMA query_only = ON")
            db.execute("SELECT scope, id, body FROM entries LIMIT 0")
            current = path.stat()
            if not os.path.samestat(identity, current) or identity.st_mtime_ns != current.st_mtime_ns:
                raise ValueError
        return db
    except (OSError, ValueError, sqlite3.Error):
        if db is not None:
            db.close()
        raise RuntimeError("Cannot open the verified catalog database.") from None


class InvalidQuery(ValueError):
    def __init__(self, field):
        super().__init__("Invalid query")
        self.field = field


def bounded_integer(args, name, default, minimum, maximum):
    if name not in args:
        return default
    text = args[name]
    if not re.fullmatch(r"[+-]?[0-9]+", text):
        raise InvalidQuery(name)
    magnitude = text.lstrip("+-").lstrip("0") or "0"
    if len(magnitude) > 10:
        raise InvalidQuery(name)
    value = int(magnitude) * (-1 if text.startswith("-") else 1)
    if not minimum <= value <= maximum:
        raise InvalidQuery(name)
    return value


def options(args, visible, single_record):
    allowed = {"fields"} if single_record else {"fields", "limit", "offset", "sort"}
    for key, values in args.lists():
        if key not in allowed:
            raise InvalidQuery("query")
        if len(values) != 1:
            raise InvalidQuery(key)
    selected = args["fields"].split(",") if "fields" in args else visible
    seen = set()
    for field in selected:
        if field not in visible or field in seen:
            raise InvalidQuery(field if NAME.fullmatch(field) else "fields")
        seen.add(field)
    order = args.get("sort", "id")
    if order not in ("id", "-id"):
        raise InvalidQuery("sort")
    limit = bounded_integer(args, "limit", 50, 1, 200)
    offset = bounded_integer(args, "offset", 0, 0, 2147483647)
    return selected, order, limit, offset


def error(status, code, message, field=None):
    details = {"code": code, "message": message}
    if field is not None:
        details["field"] = field
    response = jsonify(error=details)
    response.status_code = status
    if status == 401:
        response.headers["WWW-Authenticate"] = "Bearer"
    return response


def create_app():
    directory = Path(__file__).resolve().parent
    manifest = load_manifest(directory)
    scopes = manifest["scopes"]
    keys = load_keys(scopes)
    db = open_verified_catalog(directory / "catalog.sqlite", manifest["catalog_sha256"])
    db_lock = threading.Lock()
    cache_lock = threading.Lock()
    cache = OrderedDict()
    scope_fields = {alias: frozenset(fields) for alias, fields in scopes.items()}
    creator = os.getpid()
    service = Flask(__name__, static_folder=None)
    weakref.finalize(service, db.close)

    def read_page(scope, record_id, fields, order, limit, offset):
        # A cache belongs to exactly one verified snapshot and its scope mapping.
        key = (scope, record_id, fields, order, limit, offset)
        with cache_lock:
            hit = cache.get(key)
            if hit is not None:
                cache.move_to_end(key)
                return hit
        if record_id is None:
            direction = "DESC" if order == "-id" else "ASC"
            sql = f"SELECT id,body FROM entries WHERE scope=? ORDER BY id {direction} LIMIT ? OFFSET ?"
            params = (scope, limit, offset)
        else:
            sql = "SELECT id,body FROM entries WHERE scope=? AND id=?"
            params = (scope, record_id)
        with db_lock, closing(db.execute(sql, params)) as cursor:
            rows = cursor.fetchall()
        if record_id is not None and not rows:
            return None
        projected = []
        for row_id, body in rows:
            row = wire.loads(body)
            if not isinstance(row, dict) or row.keys() != scope_fields[scope] or row["id"] != row_id:
                raise ValueError("Invalid snapshot row")
            projected.append({field: row[field] for field in fields})
        payload = wire.dumps(projected if record_id is None else projected[0]).encode("utf-8")
        if len(payload) <= 32 * 1024:
            with cache_lock:
                cache[key] = payload
                cache.move_to_end(key)
                if len(cache) > 64:
                    cache.popitem(last=False)
        return payload

    @service.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @service.errorhandler(HTTPException)
    def http_error(exc):
        codes = {404: "not_found", 405: "method_not_allowed", 500: "internal_error"}
        response = error(exc.code, codes.get(exc.code, "request_failed"), exc.name)
        if exc.code == 405 and exc.valid_methods:
            response.headers["Allow"] = ", ".join(sorted(exc.valid_methods))
        return response

    @service.get("/healthz", provide_automatic_options=False)
    def health():
        if os.getpid() != creator:
            return error(503, "catalog_unavailable", "Load the catalog in each WSGI worker.")
        return jsonify(status="ok")

    @service.get("/v1/projects/<project>/data/<resource>", provide_automatic_options=False)
    @service.get("/v1/projects/<project>/data/<resource>/<record_id>", provide_automatic_options=False)
    def records(project, resource, record_id=None):
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not BEARER.fullmatch(token):
            return error(401, "unauthorized", "Supply a bearer credential.")
        presented = hashlib.sha256(token.encode("ascii")).digest()
        scope = None
        for alias, key in keys.items():
            if hmac.compare_digest(presented, key):
                scope = alias
        if scope is None or project != manifest["project_id"] or resource != manifest["resource"]:
            return error(403, "forbidden", "Catalog access denied.")
        if len(request.query_string) > 8192:
            return error(400, "invalid_input", "The query exceeds the supported size.", "query")
        try:
            fields, order, limit, offset = options(request.args, scopes[scope], record_id is not None)
            if record_id is not None and not UUID.fullmatch(record_id):
                raise InvalidQuery("id")
        except InvalidQuery as exc:
            return error(400, "invalid_input", "Check the requested fields and query parameters.", exc.field)
        if os.getpid() != creator:
            return error(503, "catalog_unavailable", "Load the catalog in each WSGI worker.")
        normalized_id = record_id.lower() if record_id is not None else None
        try:
            result = read_page(scope, normalized_id, tuple(fields), order, limit, offset)
            if result is None:
                return error(404, "not_found", "The requested resource or record was not found.", "")
        except (sqlite3.Error, TypeError, ValueError, RecursionError):
            return error(503, "catalog_unavailable", "The catalog could not be read.")
        response = Response(result, content_type="application/json")
        response.headers["Nexus-Definition-Version"] = str(manifest["definition_version"])
        return response

    return service


app = create_app()
