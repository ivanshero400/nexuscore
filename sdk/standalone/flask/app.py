"""WSGI entry point for a standalone NexusCore formula export."""

import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat

from flask import Flask, jsonify, request
from werkzeug.exceptions import HTTPException

from formula import FormulaError, compile_formula


BODY_LIMIT = 4096
FUNCTION_NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")
BEARER_TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{32,128}")
SIGNED_DECIMAL = re.compile(r"[+-]?[0-9]+")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON member")
        result[key] = value
    return result


def read_config(path, *, private=False):
    # Nonblocking open allows rejecting a named pipe before reading from it.
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode):
            raise ValueError("Configuration must be a regular file")
        if private and os.name == "posix" and mode & 0o077:
            raise ValueError("Keys file must permit only owner access")
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("Configuration is too large")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)


def load_project():
    try:
        manifest = read_config(Path(__file__).with_name("manifest.json"))
        if not isinstance(manifest, dict) or set(manifest) != {
            "format", "project_id", "definition_version", "definition_digest", "functions"
        }:
            raise ValueError
        if (manifest["format"] != "nexuscore.flask-functions.v1"
                or not re.fullmatch(r"[0-9a-f]{24}", manifest["project_id"])
                or not re.fullmatch(r"[0-9a-f]{64}", manifest["definition_digest"])
                or type(manifest["definition_version"]) is not int
                or not 1 <= manifest["definition_version"] < 1 << 63):
            raise ValueError
        functions = manifest["functions"]
        if not isinstance(functions, dict) or not 1 <= len(functions) <= 8:
            raise ValueError
        compiled = {}
        for name, spec in functions.items():
            if (not FUNCTION_NAME.fullmatch(name) or not isinstance(spec, dict)
                    or set(spec) != {"arity", "expression"} or type(spec["arity"]) is not int
                    or not 0 <= spec["arity"] <= 8 or not isinstance(spec["expression"], str)):
                raise ValueError
            compiled[name] = (spec["arity"], compile_formula(spec["expression"], spec["arity"]))
        return manifest["project_id"], str(manifest["definition_version"]), compiled
    except (OSError, ValueError, TypeError, RecursionError):
        raise RuntimeError("Invalid generated project manifest.") from None


def load_key_digests(functions):
    path = os.environ.get("NEXUS_EXPORT_KEYS_FILE")
    if not path:
        return {}
    try:
        keys = read_config(path, private=True)
        if not isinstance(keys, dict) or not keys.keys() <= functions.keys():
            raise ValueError
        digests = {}
        for name, token in keys.items():
            if not isinstance(token, str) or not BEARER_TOKEN.fullmatch(token):
                raise ValueError
            digest = hashlib.sha256(token.encode("ascii")).digest()
            if digest in digests.values():
                raise ValueError
            digests[name] = digest
        return digests
    except (OSError, ValueError, RecursionError):
        raise RuntimeError("Invalid function keys file. Check its format and file permissions.") from None


def read_args(raw, arity):
    body = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    if not isinstance(body, dict) or set(body) != {"args"}:
        raise ValueError
    args = body["args"]
    if not isinstance(args, list) or len(args) != arity:
        raise ValueError
    result = []
    for value in args:
        if not isinstance(value, str) or not SIGNED_DECIMAL.fullmatch(value):
            raise ValueError
        magnitude = value.lstrip("+-").lstrip("0") or "0"
        if len(magnitude) > 19:
            raise ValueError
        number = int(magnitude)
        if value.startswith("-"):
            number = -number
        if not -(1 << 63) <= number < 1 << 63:
            raise ValueError
        result.append(number)
    return result


def error_response(status, code, message):
    response = jsonify(error={"code": code, "message": message})
    response.status_code = status
    if status == 401:
        response.headers["WWW-Authenticate"] = "Bearer"
    return response


def create_app():
    project, version, functions = load_project()
    keys = load_key_digests(functions)
    service = Flask(__name__, static_folder=None)
    # Allow a single sentinel byte so a chunked body cannot hide trailing
    # data after a valid 4096-byte prefix.
    service.config["MAX_CONTENT_LENGTH"] = BODY_LIMIT + 1

    @service.after_request
    def prevent_caching(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @service.errorhandler(HTTPException)
    def http_error(error):
        status = error.code
        codes = {400: "invalid_input", 404: "not_found", 405: "method_not_allowed",
                 413: "body_too_large", 500: "internal_error"}
        response = error_response(status, codes.get(status, "request_failed"), error.name)
        if status == 405 and error.valid_methods:
            response.headers["Allow"] = ", ".join(sorted(error.valid_methods))
        return response

    @service.get("/healthz", provide_automatic_options=False)
    def health():
        return jsonify(status="ok")

    @service.post("/v1/projects/<project_id>/functions/<name>", provide_automatic_options=False)
    def invoke(project_id, name):
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not BEARER_TOKEN.fullmatch(token):
            return error_response(401, "unauthorized", "Supply a bearer credential.")
        expected = keys.get(name) if project_id == project else None
        presented = hashlib.sha256(token.encode("ascii")).digest()
        matches = hmac.compare_digest(presented, expected or bytes(32))
        if not matches or expected is None:
            return error_response(403, "forbidden", "Function access denied.")
        if request.content_length is not None and request.content_length > BODY_LIMIT:
            return error_response(400, "invalid_request", "The request exceeds 4096 bytes.")
        raw = request.get_data(cache=False)
        if len(raw) > BODY_LIMIT:
            return error_response(400, "invalid_request", "The request exceeds 4096 bytes.")
        arity, evaluate = functions[name]
        try:
            args = read_args(raw, arity)
        except (ValueError, RecursionError):
            return error_response(400, "invalid_arguments", "Supply one args array of signed decimal i64 strings.")
        try:
            result = evaluate(args)
        except FormulaError as error:
            if error.code == "function_precondition":
                return error_response(422, error.code, "Function input did not satisfy a declared condition.")
            if error.code == "function_arithmetic":
                return error_response(422, error.code, "Arithmetic outside the permitted domain.")
            return error_response(500, "internal_error", "Function evaluation failed.")
        response = jsonify(result=str(result))
        response.headers["Nexus-Definition-Version"] = version
        return response

    return service


app = create_app()
