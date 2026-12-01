#!/usr/bin/env python3
"""Compare exact wire values across PostgreSQL, both snapshot SDKs and standalone catalog targets."""

import argparse
import base64
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile

from local_client import Project, local_address
from php_catalog_fixture import export_target, install_laravel, php_catalog_app, php_version
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_queue_recovery import local_docker
from run_standalone_catalog import catalog_app, private_json
from run_standalone_flask import clean_env


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk/python"))
from nexuscore import NexusClient

FIELDS = {"low": "bigint", "high": "bigint", "amount": "decimal", "metadata": "json",
          "title": "text", "blob": "bytes", "optional": "text"}
I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1
AMOUNT = "98765432109876543210.12345678901234567890000"
BIG = 900719925474099312345678901234567890123456789
FRACTION = "0.123456789012345678901234567890123456789"
EXPONENT = "9.87654321098765432109876543210987654321e-70"
TITLE = "كتاب «المكتبة» – 𐍈 📚"
BLOB = base64.b64encode(bytes(range(256))).decode("ascii")
PROJECTED = ["metadata", "amount", "low", "high", "optional"]
NODE_SNAPSHOT = """
import { createHash } from 'node:crypto';
import { NexusClient } from './sdk/typescript/index.ts';
const {NEXUS_URL, NEXUS_PROJECT_ID, NEXUS_PROJECT_KEY} = process.env;
const bytes = await new NexusClient(NEXUS_URL, NEXUS_PROJECT_ID, NEXUS_PROJECT_KEY).catalogSnapshot(process.env.CATALOG_TEST_RESOURCE);
process.stdout.write(JSON.stringify({bytes: bytes.length, sha256: createHash('sha256').update(bytes).digest('hex')}));
"""


def specification(resource):
    fields = [{"name": name, "type": kind, "required": name != "optional"} for name, kind in FIELDS.items()]
    fields.append({"name": "published", "type": "boolean", "required": True, "private": True})
    policy = {"methods": ["GET"], "fields": list(FIELDS), "match": {"published": True}}
    return {"resources": [{"name": resource, "fields": fields}], "policies": {"review": {resource: policy}}}


def payload():
    # Standard json.dumps would coerce the fractional fixture through a float.
    metadata = ('{"large":' + str(BIG) + ',"series":[' + FRACTION + ',' + EXPONENT +
                ',false,null,{"tag":' + json.dumps(TITLE, ensure_ascii=False) + '}]}')
    return ('{"low":' + str(I64_MIN) + ',"high":' + str(I64_MAX) + ',"amount":' + json.dumps(AMOUNT) +
            ',"metadata":' + metadata + ',"title":' + json.dumps(TITLE, ensure_ascii=False) +
            ',"blob":' + json.dumps(BLOB) + ',"optional":null,"published":true}').encode("utf-8")


def typed_equal(got, expected, label):
    verify(type(got) is type(expected), f"{label} changed JSON type")
    if isinstance(expected, dict):
        verify(got.keys() == expected.keys(), f"{label} changed field projection")
        for key in expected:
            typed_equal(got[key], expected[key], f"{label}.{key}")
    elif isinstance(expected, list):
        verify(len(got) == len(expected), f"{label} changed item count")
        for i, item in enumerate(expected):
            typed_equal(got[i], item, f"{label}[{i}]")
    else:
        verify(got == expected, f"{label} changed value")


def request_bytes(base, path, key, data=None):
    headers = {"Authorization": "Bearer " + key, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    with closing(http.client.HTTPConnection(*local_address(base), timeout=10)) as conn:
        conn.request("POST" if data is not None else "GET", path, data, headers=headers)
        res = conn.getresponse()
        raw = res.read()
        verify(res.status == 200 and res.headers.get_content_type() == "application/json",
               f"Wire fixture HTTP {res.status} at {path}")
        return raw


def reads(base, key, path, row):
    number_spellings = {}
    for suffix, expected in [
        ("", [row]), ("/" + row["id"], row),
        ("?fields=" + ",".join(PROJECTED), [{k: row[k] for k in PROJECTED}]),
    ]:
        raw = request_bytes(base, path + suffix, key)
        typed_equal(json.loads(raw, parse_float=Decimal), expected, suffix or "list")
        # The independent type checks above distinguish numeric strings. This
        # second parse retains the exact number tokens emitted by PostgreSQL.
        number_spellings[suffix] = json.loads(raw, parse_float=str, parse_int=str)
    return number_spellings


def run(core, python, php=None, composer=None, resource="books"):
    with tempfile.TemporaryDirectory(prefix="nexus-catalog-wire-") as tmp:
        folder = Path(tmp)
        artifact = folder / "catalog"
        php_artifact = folder / "php-catalog"
        laravel_artifact = folder / "laravel-catalog"
        with private_database_core(core) as source:
            project = Project(source.base, source.admin, "catalog-wire")
            with closing(project.editor), closing(project.deploy):
                project.provision(specification(resource))
                frozen = project.editor.call("POST", project.path + "/freeze", {})
                project_id = project.path.rsplit("/", 1)[1]
                path = project.data(resource)
                record = json.loads(request_bytes(source.base, path, project.editor.token, payload()), parse_float=Decimal)
                row = {"id": record["id"], "low": I64_MIN, "high": I64_MAX, "amount": AMOUNT,
                       "metadata": {"large": BIG, "series": [Decimal(FRACTION), Decimal(EXPONENT), False, None,
                                                             {"tag": TITLE}]},
                       "title": TITLE, "blob": BLOB, "optional": None}
                typed_equal(record, {**row, "published": True}, "insert")
                with closing(project.issue("role:review")) as scoped:
                    native_tokens = reads(source.base, scoped.token, path, row)
                    wire = request_bytes(source.base, project.path + f"/catalog/{resource}/snapshot", scoped.token)
                    snapshot = json.loads(wire, parse_float=Decimal)
                    typed_equal(snapshot["rows"], [row], "snapshot")
                    verify(snapshot["definition_digest"] == frozen["digest"] and snapshot["fields"] == ["id", *FIELDS],
                           "Source snapshot metadata differs from its frozen grant")
                    oracle = {"sha256": hashlib.sha256(wire).hexdigest(), "bytes": len(wire)}
                    python_bytes = NexusClient(source.base, project_id, scoped.token).catalog_snapshot(resource)
                    verify(type(python_bytes) is bytes and python_bytes == wire, "Python SDK changed snapshot bytes")
                    env = {**clean_env(), "NEXUS_URL": source.base, "NEXUS_PROJECT_ID": project_id,
                           "NEXUS_PROJECT_KEY": scoped.token, "CATALOG_TEST_RESOURCE": resource}
                    result = subprocess.run(["node", "--input-type=module", "-"], cwd=ROOT, env=env,
                                            input=NODE_SNAPSHOT, capture_output=True, text=True, timeout=20, check=True)
                    typed_equal(json.loads(result.stdout), oracle, "TypeScript snapshot")
                    source_keys = folder / "source-keys"
                    private_json(source_keys, {"review": scoped.token})
                    export_target("flask", source.base, project_id, source_keys, artifact, resource=resource)
                    if php:
                        export_target("php", source.base, project_id, source_keys, php_artifact, resource=resource)
                    if composer:
                        export_target("laravel", source.base, project_id, source_keys, laravel_artifact, resource=resource)
                    source_keys.unlink()
        verify(source.process.poll() is not None, "Source core still running")
        with socket.socket() as probe:
            probe.settimeout(1)
            verify(probe.connect_ex(local_address(source.base)) != 0, "Source core listener still active")
        result = subprocess.check_output([*local_docker(), "ps", "--all", "--quiet", "--filter",
                                          "id=" + source.container], timeout=10)
        verify(not result.strip(), "Source PostgreSQL still running")
        key = secrets.token_urlsafe(32)
        runtime_keys = folder / "runtime-keys"
        private_json(runtime_keys, {"review": key})
        with catalog_app(python, artifact, runtime_keys) as flask:
            flask_tokens = reads(flask, key, path, row)
        report = {"status": "passed", "resource": resource, "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
                  "node_version": subprocess.check_output(["node", "--version"], text=True).strip(),
                  "sdk_snapshot": {**oracle, "python_bytes_identical": True, "typescript_bytes_digest_identical": True},
                  "native_reads": ["list", "record", "field_selection"], "source_database_removed": True,
                  "independent_flask_reads": ["list", "record", "field_selection"],
                  "verified_values": {"integer_min": str(I64_MIN), "integer_max": str(I64_MAX), "decimal_string": AMOUNT,
                                      "nested_integer": str(BIG), "nested_fraction": FRACTION, "nested_exponent": EXPONENT,
                                      "base64_decoded_bytes": len(base64.b64decode(BLOB)), "unicode_text": TITLE,
                                      "typed_boolean_and_json_null": True, "nullable_column": True}}
        if php:
            php_key = secrets.token_urlsafe(32)
            php_keys = folder / "php-keys"
            private_json(php_keys, {"review": php_key})
            with php_catalog_app(php, php_artifact, php_keys) as service:
                php_tokens = reads(service, php_key, path, row)
            verify(php_tokens == native_tokens == flask_tokens, "A catalog target changed a native JSON number token")
            report["independent_php_reads"] = ["list", "record", "field_selection"]
            report["standalone_numeric_tokens_match_source"] = True
            report["php_runtime"] = php_version(php)
        if composer:
            laravel_keys = folder / "laravel-keys"
            laravel_key = secrets.token_urlsafe(32)
            private_json(laravel_keys, {"review": laravel_key})
            metadata = install_laravel(php, composer, laravel_artifact, folder / "composer-home")
            with php_catalog_app(php, laravel_artifact, laravel_keys) as service:
                laravel_tokens = reads(service, laravel_key, path, row)
            verify(laravel_tokens == native_tokens, "Laravel changed a native JSON number token")
            report["independent_laravel_reads"] = ["list", "record", "field_selection"]
            report["laravel_runtime"] = metadata
        report["completed_utc"] = datetime.now(timezone.utc).isoformat()
        return source.serialize_report(report)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--core", required=True, type=executable)
    cli.add_argument("--python", required=True, type=os.path.abspath, help="Flask virtualenv Python executable")
    cli.add_argument("--php", type=os.path.abspath, help="also verify a PHP catalog using this PHP CLI with PDO SQLite")
    cli.add_argument("--composer", type=os.path.abspath, help="also verify the Laravel target using Composer and --php")
    cli.add_argument("--resource", default="books", help="resource name to define and export in the disposable project")
    cli.add_argument("--output", type=Path)
    opts = cli.parse_args()
    if opts.composer and not opts.php:
        cli.error("--composer requires --php")
    signal.signal(signal.SIGTERM, interrupt)
    report = run(opts.core, opts.python, opts.php, opts.composer, opts.resource)
    if opts.output:
        opts.output.write_text(report, encoding="utf-8")
    print(report, end="")
