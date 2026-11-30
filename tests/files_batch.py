#!/usr/bin/env python3
"""Exercise transactional batches and isolated attachment storage on a local instance."""

import argparse
import http.client
import json
from urllib.parse import urlencode

from local_client import Api, Project, admin_key


def verify(condition, message):
    if not condition:
        raise AssertionError(message)


def transfer(who, method, path, data, expected):
    connection = http.client.HTTPConnection(who.host, who.port, timeout=10)
    try:
        connection.request(method, path, data, {"Authorization": f"Bearer {who.token}", "Content-Type": "application/octet-stream"})
        result = connection.getresponse()
        verify(result.status == expected, f"{method} {path}: expected {expected}, received {result.status}")
        return result.headers, result.read()
    finally:
        connection.close()


def run(base):
    token = admin_key()
    a, b = Project(base, token, "media"), Project(base, token, "other-media")
    w, r = a.issue("writer"), a.issue("reader")
    try:
        a.provision({"resources":[{"name":"items","fields":[{"name":"sku","type":"text","required":True,"unique":True}]}]})
        insert = {"method":"POST", "resource":"items", "body":{"sku":"one"}}
        write_batch = {"operations":[insert, insert]}
        r.call("POST", a.path + "/batch", write_batch, expect=(403,))
        w.call("POST", a.path + "/batch", write_batch, expect=(409,))
        verify(r.call("GET", a.data("items")) == [], "Partial batch leaked a row")
        result = w.call("POST", a.path + "/batch", {"operations":[insert, {"method":"GET","resource":"items"}]})
        verify(result[1][0]["id"] == result[0]["id"], "Batch read did not see its preceding write")
        item = b"Attachment bytes\x00\x01\xff"
        files = a.path + "/files"
        upload = files + "?" + urlencode({"name":"report.bin"})
        transfer(r, "POST", upload, item, 403)
        _, created = transfer(w, "POST", upload, item, 200)
        object_id = json.loads(created)["id"]
        _, replay = transfer(w, "POST", upload, item, 200)
        verify(json.loads(replay)["id"] == object_id, "Duplicate upload lost stable identity")
        verify(len(r.call("GET", files)) == 1, "Duplicate upload consumed a second entry")
        headers, contents = transfer(r, "GET", files + "/" + object_id, None, 200)
        verify(contents == item, "Attachment bytes changed")
        verify(headers["Content-Type"] == "application/octet-stream" and headers["X-Content-Type-Options"] == "nosniff" and headers["Content-Disposition"].startswith("attachment"), "Unsafe download metadata")
        transfer(b.editor, "GET", b.path + "/files/" + object_id, None, 404)
        transfer(b.editor, "GET", files + "/" + object_id, None, 403)
        transfer(w, "POST", upload, b"", 413)
        transfer(w, "POST", upload, bytes(1024 * 1024 + 1), 413)
        r.call("DELETE", files + "/" + object_id, expect=(403,))
        w.call("DELETE", files + "/" + object_id)
        transfer(r, "GET", files + "/" + object_id, None, 404)
        print("PASS atomic batch and attachment roles, isolation, size, download headers and deduplication")
    finally:
        for client in (a.editor, a.deploy, b.editor, b.deploy, w, r):
            client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    run(parser.parse_args().base)
