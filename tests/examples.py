#!/usr/bin/env python3
"""Install and exercise five independent backends through the NexusCore HTTP API."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
from uuid import uuid4

from local_client import Api, Project, admin_key


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
DENIED = (401, 403, 404)


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def race(api, project, path, bodies):
    gate = threading.Barrier(len(bodies))

    def submit(body):
        client = Api(project.base, api.token)
        try:
            gate.wait(timeout=10)
            status, _ = client.raw("POST", path, body, {"Idempotency-Key": str(uuid4())})
            return status
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=len(bodies)) as pool:
        return list(pool.map(submit, bodies))


def one_winner(statuses):
    check(sum(200 <= code < 300 for code in statuses) == 1, f"Expected one winner, got {statuses}")
    check(statuses.count(409) == len(statuses) - 1, f"Expected conflicts, got {statuses}")


def store(p, write, read):
    data = {"sku":"P-001", "title":"Tea", "unit_price":"12.50", "stock":1}
    item = p.editor.call("POST", p.data("products"), {**data, "supplier_note":"internal"})
    row = read.call("GET", p.data("products", item["id"]))
    check("supplier_note" not in row, "Private field appeared in public output")
    write.call("PATCH", p.data("products", item["id"]), {"supplier_note":"override"}, expect=(400, 403, 422))
    read.call("GET", p.data("products", fields="supplier_note"), expect=(400, 403, 422))
    op = p.issue("operation:purchase")
    url = p.path + "/operations/purchase"
    try:
        op.call("GET", p.data("products"), expect=DENIED)
        read.call("POST", url, {"product":item["id"],"quantity":1,"number":"DENIED"}, expect=DENIED)
        statuses = race(op, p, url, [{"product":item["id"], "quantity":1, "number":f"O-{i}"} for i in range(2)])
        one_winner(statuses)
        check(read.call("GET", p.data("products", item["id"]))["stock"] == 0, "Inventory mismatch")
        orders = read.call("GET", p.data("orders"))
        lines = read.call("GET", p.data("order_lines"))
        check(len(orders) == len(lines) == 1 and lines[0]["order_id"] == orders[0]["id"], "Order transaction mismatch")
    finally:
        op.close()


def social(p, write, read):
    def add(table, **values):
        return write.call("POST", p.data(table), values)["id"]

    ada, noor = add("profiles", handle="ada"), add("profiles", handle="noor")
    post = add("posts", author_id=ada, body="First release", published=True)
    draft = add("posts", author_id=ada, body="Draft", published=False)
    feed = p.issue("role:feed")
    try:
        rows = feed.call("GET", p.data("posts"))
        check([r["id"] for r in rows] == [post], "Feed policy exposed an unpublished post")
        feed.call("GET", p.data("posts", draft), expect=(404,))
        feed.call("PATCH", p.data("posts", post), {"body": "Edited"}, expect=(403,))
    finally:
        feed.close()
    add("comments", author_id=noor, post_id=post, body="Following")
    pair = {"follower_id": noor, "followed_id": ada}
    one_winner(race(write, p, p.data("follows"), [pair, pair]))
    mira = add("profiles", handle="mira")
    add("follows", follower_id=noor, followed_id=mira)
    add("follows", follower_id=mira, followed_id=ada)
    check(len(read.call("GET", p.data("follows"))) == 3, "Follow uniqueness must apply to the pair")
    rows = read.call("GET", p.data("comments", fields="body,post_id", **{"filter.post_id":post}))
    check(rows == [{"body":"Following","post_id":post}], "Comment lookup/projection mismatch")
    write.call("POST", p.data("comments"), {"author_id":noor,"post_id":str(uuid4()),"body":"orphan"}, expect=(400, 409, 422))


def booking(p, write, read):
    provider = write.call("POST", p.data("providers"), {"display_name":"Clinic"})
    slot = write.call("POST", p.data("slots"), {"provider_id":provider["id"],"starts_at":"2030-01-14T09:00:00Z"})
    one_winner(race(write, p, p.data("bookings"), [{"slot_id":slot["id"],"status":"reserved"}] * 2))
    rows = read.call("GET", p.data("bookings", **{"filter.slot_id":slot["id"]}))
    check(len(rows) == 1, "Slot was reserved twice")


def rides(p, write, read):
    drivers = [write.call("POST", p.data("drivers"), {"display_name":name,"available":True}) for name in ("Ana", "Ari")]
    ride = write.call("POST", p.data("rides"), {"pickup":"station","dropoff":"museum","state":"open"})
    op = p.issue("operation:assign")
    try:
        one_winner(race(op, p, p.path + "/operations/assign", [{"ride":ride["id"],"driver":d["id"]} for d in drivers]))
    finally:
        op.close()
    assignments = read.call("GET", p.data("assignments"))
    active = [d for d in read.call("GET", p.data("drivers")) if not d["available"]]
    check(len(assignments) == len(active) == 1 and assignments[0]["driver_id"] == active[0]["id"], "Driver allocation did not roll back")


def knowledge(p, write, read):
    a, b = [write.call("POST", p.data("papers"), {"doi":f"demo/{i}","title":name}) for i,name in enumerate(("Evidence","Synthesis"))]
    topic = write.call("POST", p.data("topics"), {"label":"databases"})
    for doc in (a, b):
        write.call("POST", p.data("paper_topics"), {"paper_id":doc["id"],"topic_id":topic["id"]})
    write.call("POST", p.data("citations"), {"source_id":b["id"],"cited_id":a["id"]})
    edges = read.call("GET", p.data("citations", **{"filter.source_id":b["id"]}))
    check(len(edges) == 1, "Citation lookup mismatch")
    doc = read.call("GET", p.data("papers", edges[0]["cited_id"]))
    check(doc["title"] == "Evidence", "Citation traversal mismatch")
    links = read.call("GET", p.data("paper_topics", **{"filter.topic_id":topic["id"]}))
    check({x["paper_id"] for x in links} == {a["id"],b["id"]}, "Topic links mismatch")
    write.call("PATCH", p.data("papers", a["id"]), {"title":"Updated evidence"})
    check(read.call("GET", p.data("papers", a["id"]))["title"] == "Updated evidence", "Record update failed")


DEMOS = {"store": store, "social": social, "booking": booking, "rides": rides, "knowledge": knowledge}


def run(base, names, freeze=False):
    previous = None
    token = admin_key()
    for name in names:
        spec = json.loads((EXAMPLES / name / "spec.json").read_text())
        p = Project(base, token, name)
        try:
            version = p.provision(spec)
            read, write = p.issue("reader"), p.issue("writer")
            try:
                resource = spec["resources"][0]["name"]
                read.call("POST", p.data(resource), {}, expect=DENIED)
                if previous:
                    read.call("GET", previous, expect=DENIED)
                anonymous = Api(base)
                try:
                    anonymous.call("GET", p.data(resource), expect=DENIED)
                finally:
                    anonymous.close()
                if freeze:
                    p.editor.call("POST", p.path + "/freeze", {})
                    check(p.editor.call("GET", p.path + "/schema")["mode"] == "production", "Project did not freeze")
                    p.editor.call("POST", p.path + "/schema", {"base_version":version,"spec":spec}, expect=(403, 405, 409, 423))
                DEMOS[name](p, write, read)
                previous = p.data(resource)
                print(f"PASS {name} project {p.path.rsplit('/', 1)[1]}", flush=True)
            finally:
                read.close()
                write.close()
        finally:
            p.editor.close()
            p.deploy.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    parser.add_argument("--demo", choices=list(DEMOS), action="append")
    parser.add_argument("--freeze", action="store_true", help="Exercise each demo against a frozen production schema")
    args = parser.parse_args()
    run(args.base, args.demo or list(DEMOS), args.freeze)
