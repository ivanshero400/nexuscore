#!/usr/bin/env python3
"""Verify project access, template evolution, idempotency and archival against local HTTP."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from uuid import uuid4

from local_client import Api, Project, admin_key


def verify(condition, message):
    if not condition:
        raise AssertionError(message)


def run(base):
    root = Api(base, admin_key())
    p = Project(base, root.token, "access")
    other = Project(base, root.token, "other")
    spec = {"resources": [{"name": "notes", "fields": [{"name": "body", "type": "text", "required": True}]}]}
    v = p.provision(spec)
    other.provision(spec)
    writer = p.issue("writer")
    credentials = p.editor.call("POST", p.path + "/keys", {"role": "reader"})
    reader = Api(base, credentials["key"])
    try:
        for credential in (writer, reader, p.deploy):
            credential.call("GET", p.path + "/keys", expect=(403,))
            credential.call("POST", p.path + "/schema", {"base_version": v, "spec": spec}, expect=(403,))
        for credential in (writer, reader, p.editor, p.deploy):
            credential.call("GET", other.data("notes"), expect=(403, 404))
        credentials_list = p.editor.call("GET", p.path + "/keys")
        verify(all("key" not in item and "digest" not in item for item in credentials_list), "Key material appeared in listing")
        headers = {"Idempotency-Key": str(uuid4())}

        def submit(_):
            api = Api(base, writer.token)
            try:
                return api.call("POST", p.data("notes"), {"body": "record once"}, headers=headers)
            finally:
                api.close()

        with ThreadPoolExecutor(max_workers=3) as pool:
            copies = list(pool.map(submit, range(3)))
        ids = {entry["id"] for entry in copies}
        verify(len(ids) == 1 and len(reader.call("GET", p.data("notes"))) == 1, "Concurrent retries wrote duplicate rows")
        writer.call("POST", p.data("notes"), {"body": "different"}, headers=headers, expect=(409,))
        next_spec = deepcopy(spec)
        next_spec["resources"][0]["fields"].append({"name": "description", "type": "text"})
        p.editor.call("POST", p.path + "/schema/plan", {"base_version": v, "spec": next_spec})
        verify(p.editor.call("GET", p.path + "/schema")["version"] == v, "Dry run advanced the schema version")
        p.editor.call("POST", p.path + "/schema", {"base_version": v, "spec": next_spec})
        p.editor.call("POST", p.path + "/schema", {"base_version": v, "spec": next_spec}, expect=(409,))
        live = p.editor.call("GET", p.path + "/schema")
        p.editor.call("POST", p.path + "/schema", {"base_version": live["version"], "spec": {"resources": []}}, expect=(409,))
        original = reader.call("GET", p.data("notes", next(iter(ids))))
        verify(original["body"] == "record once", "Unsafe attempt changed data")
        p.editor.call("DELETE", p.path + "/keys/" + credentials["id"])
        reader.call("GET", p.data("notes"), expect=(403, 404))
        root.call("PATCH", p.path, {"status": "archived"})
        writer.call("GET", p.data("notes"), expect=(403, 404))
        root.call("PATCH", p.path, {"status": "active"})
        verify(len(writer.call("GET", p.data("notes"))) == 1, "Reactivated project lost data")
        print("PASS scope, revocation, archive, dry run, unsafe migration and concurrent idempotency")
    finally:
        for client in (root, reader, writer, p.deploy, p.editor, other.deploy, other.editor):
            client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    run(parser.parse_args().base)
