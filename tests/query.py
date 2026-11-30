"""Check scoped joins and opaque cursor pages on a local project."""
import argparse
import copy
import json
from pathlib import Path
from uuid import uuid4

from local_client import Api, Project, admin_key


def user(base, project, mailbox):
    guest = Api(base)
    email = f"{uuid4().hex}@example.test"
    guest.call("POST", project.path + "/auth/magic", {"email": email})
    for path in mailbox.glob("identity-*.json"):
        msg = json.loads(path.read_bytes())
        if msg["to"] == email:
            session = guest.call("POST", project.path + "/auth/verify", {"token": msg["token"]})
            return Api(base, session["access_token"]), session["user"]["id"]
    raise AssertionError("Missing local verification message")


def run(base, mailbox):
    project = Project(base, admin_key(), "joins")
    owner, owner_id = user(base, project, mailbox)
    _, other_id = user(base, project, mailbox)
    owner_field = {"name":"owner","type":"uuid","required":True,"private":True}
    private = {"name":"secret","type":"text","private":True}
    published = {"name":"published","type":"boolean"}
    spec = {"resources":[
        {"name":"authors","owner_field":"owner","fields":[owner_field,private,published,{"name":"name","type":"text"}]},
        {"name":"posts","owner_field":"owner","fields":[owner_field,private,published,{"name":"title","type":"text"},
          {"name":"author","type":"uuid","references":"authors"},{"name":"hidden_author","type":"uuid","references":"authors","private":True}]}],
        "policies":{"published":{
            "posts":{"methods":["GET"],"fields":["title","author"],"match":{"published":True}},
            "authors":{"methods":["GET"],"fields":["name"],"match":{"published":True}}},
          "limited":{"posts":{"methods":["GET"],"fields":["title","author"]}}}}
    project.provision(spec)
    ids = {}
    for name, uid, visible in [("Alice", owner_id,True),("Hidden",other_id,False),("Bob",other_id,True)]:
        ids[name] = project.editor.call("POST", project.data("authors"), {"name":name,"owner":uid,"published":visible,"secret":"s"})["id"]
    for title, author, uid, visible in [("a","Alice",owner_id,True),("b","Hidden",owner_id,True),
                                      ("c","Bob",owner_id,True),("d","Alice",other_id,False)]:
        project.editor.call("POST",project.data("posts"),{"title":title,"owner":uid,"published":visible,
                            "author":ids[author],"hidden_author":ids[author],"secret":"s"})
    limited = project.issue("role:limited")
    published_role = project.issue("role:published")
    path = project.path + "/query"
    req = {"resource":"posts","fields":["title"],"include":[{"via":"author","fields":["name"]}],"limit":2}
    page = published_role.call("POST",path,req)
    later = published_role.call("POST",path,{**req,"cursor":page["next_cursor"]})
    assert len(page["items"]) == 2 and len(later["items"]) == 1 and "next_cursor" not in later
    flattened = page["items"] + later["items"]
    assert all(set(row["data"]) == {"title"} and set(row["related"]) == {"author"} for row in flattened)
    assert {r["data"]["title"]:r["related"]["author"] for r in flattened} == {
        "a":{"name":"Alice"}, "b":None, "c":{"name":"Bob"}}
    source = f'{json.dumps(flattened)} {page["next_cursor"]}'
    assert all(record_id not in source for record_id in ids.values())
    # Private fields, hidden match keys and ungranted target resources cannot serve as filters or projections.
    limited.call("POST",path,req,expect=(403,))
    for bad in [{**req,"fields":["secret"]},{**req,"where":[{"field":"published","value":True}]},
                {**req,"include":[{"via":"hidden_author","fields":["name"]}]},
                {**req,"include":[{"via":"author","fields":["secret"]}]},
                {**req,"include":[{"via":"author","fields":["name"],"where":[{"field":"secret","value":"s"}]}]}]:
        published_role.call("POST",path,bad,expect=(400,403))
    scoped = owner.call("POST",path,{**req,"limit":10})
    assert {r["data"]["title"]:r["related"]["author"] for r in scoped["items"]} == {
        "a":{"name":"Alice"}, "b":None, "c":None}
    scoped = published_role.call("POST",path,{**req,"where":[{"field":"title","value":"a"}],"include":[
        {"via":"author","fields":["name"],"where":[{"field":"name","value":"Bob"}]}]})
    assert scoped["items"] == [{"data":{"title":"a"},"related":{"author":None}}]
    cursor = page["next_cursor"]
    for actor, body in [(project.editor,{**req,"cursor":cursor}), (published_role,{**req,"limit":1,"cursor":cursor}),
                        (published_role,{**req,"cursor":"!"+cursor})]:
        actor.call("POST",path,body,expect=(400,))
    # A stable dataset paginates with neither lost nor repeated records.
    full = project.editor.call("POST",path,{**req,"fields":["id","title"],"limit":100})
    sequence = []
    with_id = {**req,"fields":["id","title"],"limit":1}
    while True:
        result = project.editor.call("POST",path,with_id)
        sequence.extend(r["data"]["id"] for r in result["items"])
        if "next_cursor" not in result: break
        with_id["cursor"] = result["next_cursor"]
    assert sequence == sorted({r["data"]["id"] for r in full["items"]})
    state = project.editor.call("GET",project.path+"/schema")
    revised = copy.deepcopy(spec)
    revised["resources"][0]["fields"].append({"name":"bio","type":"text"})
    project.editor.call("POST",project.path+"/schema",{"base_version":state["version"],"spec":revised})
    published_role.call("POST",path,{**req,"cursor":cursor},expect=(400,))
    project.deploy.call("POST",path,req,expect=(403,))
    print("PASS scoped base and related rows, owner sessions, hidden fields/filters, exact projection, cursor ordering/binding/tamper/schema invalidation")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--base", default="http://127.0.0.1:8080")
    p.add_argument("--mailbox", type=Path, required=True)
    args = p.parse_args()
    run(args.base, args.mailbox)
