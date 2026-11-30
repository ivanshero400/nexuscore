"""Queue and signed webhook acceptance on a disposable loopback NexusCore API."""
import base64
import concurrent.futures
import hashlib
import hmac
import http.server
import json
import os
import secrets
import subprocess
import threading
import time

from local_client import Api, Project, admin_key


def main():
    base = os.getenv("NEXUS_URL", "http://127.0.0.1:8080")
    project = Project(base, admin_key(), "jobs")
    other = Project(base, admin_key(), "jobs-other")
    worker = project.issue("queue:billing")
    webhook = project.issue("queue:webhook")
    writer = project.issue("writer")
    reader = project.issue("reader")
    queue = project.path + "/jobs"
    payload = {"channel": "billing", "payload": {"invoice": "a"}}
    hdr = {"Idempotency-Key": "invoice-a"}
    job = writer.call("POST", queue, payload, headers=hdr)
    assert writer.call("POST", queue, payload, headers=hdr)["id"] == job["id"]
    writer.call("POST", queue, {**payload, "payload": {"invoice": "b"}}, headers=hdr, expect=(409,))
    writer.call("POST", queue + "/claim", {"channel": "billing"}, expect=(403,))
    worker.call("POST", queue + "/claim", {"channel": "webhook"}, expect=(403,))
    other.editor.call("GET", other.path + "/jobs/" + job["id"], expect=(404,))

    def claim(_):
        client = Api(base, worker.token)
        try:
            return client.call("POST", queue + "/claim", {"channel": "billing"})["job"]
        finally:
            client.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        claims = [c for c in pool.map(claim, range(4)) if c]
    assert len(claims) == 1 and claims[0]["payload"] == payload["payload"]
    lease = {"channel": "billing", "lease": claims[0]["lease"]}
    status_url = f"{queue}/{job['id']}"
    second_worker = project.issue("queue:billing")
    second_worker.call("POST", status_url + "/ack", lease, expect=(409,))
    assert worker.call("POST", status_url + "/fail", lease)["status"] == "queued"
    assert worker.call("POST", queue + "/claim", {"channel": "billing"})["job"] is None
    time.sleep(2.2)
    retry = worker.call("POST", queue + "/claim", {"channel": "billing"})["job"]
    assert retry["attempts"] == 2 and retry["lease"] != lease["lease"]
    worker.call("POST", status_url + "/ack", lease, expect=(409,))
    lease["lease"] = retry["lease"]
    for _ in range(2):
        assert worker.call("POST", status_url + "/ack", lease)["status"] == "done"
    assert "payload" not in reader.call("GET", status_url)
    writer.call("POST", queue, {"channel": "webhook", "payload": {}}, headers=hdr, expect=(403,))
    delayed = writer.call("POST", queue, {**payload, "delay_seconds": 100}, headers={"Idempotency-Key":"later"})
    assert delayed["status"] == "queued" and worker.call("POST", queue + "/claim", {"channel":"billing"})["job"] is None

    secret = secrets.token_bytes(32)
    delivered = threading.Event()
    class Receiver(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            event = self.headers["Nexus-Delivery-ID"]
            timestamp = self.headers["Nexus-Timestamp"]
            digest = hmac.new(secret, f"{timestamp}.{event}.".encode()+body, hashlib.sha256).hexdigest()
            valid = (self.headers.get("Authorization") is None and abs(time.time()-int(timestamp)) < 300
                     and hmac.compare_digest("v1="+digest,self.headers["Nexus-Signature"])
                     and json.loads(body)=={"example":1})
            if valid: delivered.set()
            self.send_response(204 if valid else 400); self.end_headers()
        def log_message(self, *args):
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1",0), Receiver) as destination:
        thread = threading.Thread(target=destination.serve_forever, daemon=True)
        thread.start()
        env = {**os.environ, "NEXUS_URL":base, "NEXUS_QUEUE_KEY":webhook.token,
               "NEXUS_PROJECT_ID":project.path.split("/")[-1],
               "NEXUS_WEBHOOK_URL":f"http://127.0.0.1:{destination.server_port}/hook",
               "NEXUS_WEBHOOK_SECRET":base64.b64encode(secret).decode(), "NEXUS_WEBHOOK_LOCAL_TEST":"true"}
        job = project.editor.call("POST", queue, {"channel":"webhook","payload":{"example":1}}, headers=hdr)
        process = subprocess.Popen([os.getenv("NEXUS_WEBHOOK_BIN","./nexus-webhook")],env=env)
        try:
            assert delivered.wait(12), "worker did not deliver a valid signed event"
            for _ in range(30):
                if reader.call("GET",queue+"/"+job["id"])["status"]=="done":
                    break
                time.sleep(0.1)
            else:
                raise AssertionError("worker did not acknowledge delivery")
        finally:
            process.terminate(); process.wait(timeout=10)
            destination.shutdown(); thread.join()
    print("PASS queue idempotency, exclusive claims, channel isolation, delayed work, stale lease rejection, retry/ack and signed webhook")

if __name__=="__main__":
    main()
