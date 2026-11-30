#!/usr/bin/env python3
"""Check real SSE over HTTP, resource scoping, reconnect, revocation and transaction visibility."""

import argparse
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import http.client
import json

from local_client import Api, Project, admin_key


def verify(condition, message):
    if not condition:
        raise AssertionError(message)


class Stream:
    def __init__(self, client, path, cursor=None):
        self.connection = http.client.HTTPConnection(client.host, client.port, timeout=6)
        headers = {"Accept":"text/event-stream", "Authorization": "Bearer " + client.token}
        if cursor:
            headers["Last-Event-ID"] = str(cursor)
        self.connection.request("GET", path, headers=headers)
        self.response = self.connection.getresponse()
        verify(self.response.status == 200 and self.response.getheader("Content-Type") == "text/event-stream", "Subscription failed")
        verify(self.next()["event"] == "ready", "Missing SSE readiness event")

    def next(self):
        fields = {}
        while True:
            raw = self.response.readline(4096)
            if not raw:
                return None
            if raw in (b"\n", b"\r\n"):
                return fields
            name, _, value = raw.decode().strip().partition(":")
            fields[name] = value.lstrip()

    def close(self):
        self.response.close()
        self.connection.close()


def run(base):
    token = admin_key()
    p, other = Project(base, token, "stream"), Project(base, token, "other-stream")
    spec = {"resources": [
        {"name":"products","realtime":True,"fields":[{"name":"name","type":"text","unique":True}]},
        {"name":"changes","realtime":True,"fields":[{"name":"label","type":"text"}]},
        {"name":"quiet","fields":[{"name":"label","type":"text"}]},
    ]}
    p.provision(spec)
    other.provision(spec)
    issued = p.editor.call("POST", p.path + "/keys", {"role":"reader"})
    read = Api(base, issued["key"])
    limited = p.issue("operation:checkout")
    url = p.path + "/events?resource=products"
    try:
        read.call("GET", p.path + "/events?resource=quiet", expect=(404,))
        limited.call("GET", url, expect=(403,))
        other.editor.call("GET", url, expect=(403,))
        read.call("GET", url + "&after=-1", expect=(400,))
        stream = Stream(read, url)
        try:
            with ThreadPoolExecutor(max_workers=1) as worker:
                incoming = worker.submit(stream.next)
                other.editor.call("POST", other.data("products"), {"name":"private to another project"})
                p.editor.call("POST", p.data("changes"), {"label":"unrelated resource"})
                duplicate = {"method":"POST","resource":"products","body":{"name":"rolled back"}}
                p.editor.call("POST", p.path + "/batch", {"operations":[duplicate,duplicate]}, expect=(409,))
                try:
                    incoming.result(timeout=0.8)
                except TimeoutError:
                    pass
                else:
                    raise AssertionError("Subscription received a cross-project, different-resource or rolled-back event")
                row = p.editor.call("POST", p.data("products"), {"name":"confidential fixture"})
                event = incoming.result(timeout=3)
                verify(event["event"] == "changed" and json.loads(event["data"]) == {}, "Event data leaked a record")
                cursor = int(event["id"])
                verify(cursor > 0, "Invalid change cursor")
        finally:
            stream.close()
        p.editor.call("PATCH", p.data("products", row["id"]), {"name":"while disconnected"})
        stream = Stream(read, url, cursor)
        try:
            resumed = stream.next()
            verify(resumed["event"] == "changed" and int(resumed["id"]) > cursor and json.loads(resumed["data"]) == {}, "Missed change after SSE resume")
            p.editor.call("DELETE", p.path + "/keys/" + issued["id"])
            verify(stream.next() is None, "Active subscription survived credential revocation")
        finally:
            stream.close()
        print("PASS SSE tenant and resource scoping, rollback, payload privacy, reconnect and active-key revocation")
    finally:
        for client in (read, limited, p.editor, p.deploy, other.editor, other.deploy):
            client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    run(parser.parse_args().base)
