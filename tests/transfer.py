"""Round-trip project definitions, cyclic references, bytes and files over HTTP."""
import copy
import json
import os

from files import request
from local_client import Project, admin_key, local_address


def main():
    base = os.getenv("NEXUS_URL", "http://127.0.0.1:8080")
    source = Project(base, admin_key(), "transfer-source")
    target = Project(base, admin_key(), "transfer-target")
    frozen = Project(base, admin_key(), "transfer-frozen")
    schema = {"resources": [
        {"name": "child", "fields": [
            {"name": "up", "type": "uuid", "references": "parent", "required": True},
            {"name": "price", "type": "decimal"},
            {"name": "attachment", "type": "bytes", "private": True}]},
        {"name": "parent", "fields": [{"name": "down", "type": "uuid", "references": "child"}]},
    ]}
    source.provision(schema)
    parent = source.editor.call("POST", source.data("parent"), {})
    child = source.editor.call("POST", source.data("child"), {
        "up": parent["id"], "price": "9876543210123456789.12345", "attachment": "AP8="})
    source.editor.call("PATCH", source.data("parent", parent["id"]), {"down": child["id"]})
    payload = b"file\x00data" * 100000
    status, _, body = request(local_address(base), source.editor.token, "POST", source.path + "/files?name=example.bin", payload)
    assert status == 200
    file_id = json.loads(body)["id"]

    bundle = source.editor.call("GET", source.path + "/export")
    assert set(bundle) == {"format", "spec", "records", "files"}
    assert set(bundle["records"]) == {"parent", "child"}
    assert source.editor.token not in json.dumps(bundle)
    reader = source.issue("reader")
    reader.call("GET", source.path + "/export", expect=(403,))
    source.deploy.call("GET", source.path + "/export", expect=(403,))
    source.editor.call("POST", target.path + "/import", bundle, expect=(403,))
    target.issue("writer").call("POST", target.path + "/import", bundle, expect=(403,))
    frozen.editor.call("POST", frozen.path + "/freeze", {})
    frozen.editor.call("POST", frozen.path + "/import", bundle, expect=(409,))
    assert frozen.editor.call("GET", frozen.path + "/schema")["version"] == 0

    # Errors in the last stage must release all new tables, rows and files.
    broken = copy.deepcopy(bundle)
    broken["files"][0]["id"] = "0" * 64
    target.editor.call("POST", target.path + "/import", broken, expect=(400,))
    assert target.editor.call("GET", target.path + "/schema")["version"] == 0
    assert target.editor.call("GET", target.path + "/files") == []
    broken = copy.deepcopy(bundle)
    broken["records"]["child"][0]["up"] = "12345678-1234-4567-8901-234567890123"
    target.editor.call("POST", target.path + "/import", broken, expect=(400,))

    # A file-only target is occupied before its first definition.
    status, _, body = request(local_address(base), target.editor.token, "POST", target.path + "/files?name=occupied.bin", payload)
    assert status == 200
    target.editor.call("POST", target.path + "/import", bundle, expect=(409,))
    assert target.editor.call("GET", target.path + "/schema")["version"] == 0
    target.editor.call("DELETE", target.path + "/files/" + json.loads(body)["id"])

    result = target.editor.call("POST", target.path + "/import", bundle)
    assert (result["rows"], result["files"], result["version"]) == (2, 1, 1)
    restored = target.editor.call("GET", target.data("child", child["id"]))
    assert restored["up"] == parent["id"] and restored["price"] == "9876543210123456789.12345"
    assert restored["attachment"] == "AP8="
    assert target.editor.call("GET", target.data("parent", parent["id"]))["down"] == child["id"]
    status, _, content = request(local_address(base), target.editor.token, "GET", target.path + "/files/" + file_id)
    assert status == 200 and content == payload
    target.editor.call("POST", target.path + "/import", bundle, expect=(409,))
    print("PASS transfer roundtrip, native UUID cycles, decimal and bytes, attachment identity, scope, freeze, atomic rollback")


if __name__ == "__main__":
    main()
