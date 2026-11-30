#!/usr/bin/env python3
"""Verify the effective row, method and field boundaries of a project-defined catalog role."""

import argparse
from copy import deepcopy
from uuid import uuid4

from local_client import Project, admin_key


def verify(condition, message):
    if not condition:
        raise AssertionError(message)


def run(base):
    p = Project(base, admin_key(), "policies")
    spec = {
        "resources": [
            {"name": "products", "fields": [
                {"name":"name", "type":"text", "required":True},
                {"name":"published", "type":"boolean", "required":True},
                {"name":"cost", "type":"decimal"},
            ]},
            {"name":"accounting", "fields":[{"name":"memo", "type":"text"}]},
        ],
        "policies": {"catalog": {"products": {
            "methods": ["GET","POST","PATCH"], "fields": ["name"], "match": {"published": True},
        }}},
    }
    version = p.provision(spec)
    role = p.issue("role:catalog")
    try:
        hidden = p.editor.call("POST", p.data("products"), {"name":"draft", "published":False, "cost":"29.75"})
        role.call("GET", p.data("products", hidden["id"]), expect=(404,))
        role.call("PATCH", p.data("products", hidden["id"]), {"name":"edited"}, expect=(404,))
        role.call("GET", p.data("accounting"), expect=(403,))
        role.call("POST", p.path + "/batch", {"operations":[{"resource":"products","method":"GET"}]}, expect=(403,))
        for query in ({"fields":"cost"}, {"sort":"-cost"}, {"filter.cost":"29.75"}, {"fields":"published"}):
            role.call("GET", p.data("products", **query), expect=(400,403))
        role.call("POST", p.data("products"), {"name":"draft", "published":False}, expect=(400,403))
        role.call("POST", p.data("products"), {"name":"value", "cost":"0.01"}, expect=(400,403))
        headers = {"Idempotency-Key": str(uuid4())}
        row = role.call("POST", p.data("products"), {"name":"visible"}, headers=headers)
        verify(set(row) == {"id","name"}, "Role create response disclosed restricted columns")
        visible = p.editor.call("GET", p.data("products", row["id"]))
        verify(visible["published"] is True, "Role insert did not set its row predicate")
        listing = role.call("GET", p.data("products", sort="name", **{"filter.name":"visible"}))
        verify(listing == [row] and role.call("GET", p.data("products")) == [row], "Role listing disclosed or omitted records")
        role.call("PATCH", p.data("products", row["id"]), {"published":True}, expect=(400,403))
        role.call("DELETE", p.data("products", row["id"]), expect=(403,))
        edited = role.call("PATCH", p.data("products", row["id"]), {"name":"updated"})
        verify(edited["name"] == "updated" and set(edited) == {"name","id"}, "Scoped patch response mismatch")
        p.editor.call("PATCH", p.data("products", row["id"]), {"published":False})
        verify(role.call("GET", p.data("products")) == [], "Unpublished row remained accessible")
        tightened = deepcopy(spec)
        tightened["policies"]["catalog"]["products"]["methods"] = ["GET"]
        p.editor.call("POST", p.path + "/schema", {"base_version":version,"spec":tightened})
        role.call("POST", p.data("products"), {"name":"visible"}, headers=headers, expect=(403,409))
        role.call("POST", p.data("products"), {"name":"new"}, expect=(403,))
        print("PASS scoped methods, fields, query visibility, predicate-bound inserts, updates and policy revision")
    finally:
        for client in (role, p.editor, p.deploy):
            client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    run(parser.parse_args().base)
