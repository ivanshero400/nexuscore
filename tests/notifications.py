"""Exercise recipient-only inboxes and the real SMTP worker against a local TLS server."""
import argparse
import concurrent.futures
import email
import email.policy
import os
from pathlib import Path
import socketserver
import ssl
import subprocess
import tempfile
import threading

from local_client import Api, Project, admin_key
from query import user


def run(base, mailbox):
    project = Project(base, admin_key(), "notices")
    owner, owner_id = user(base, project, mailbox)
    stranger, _ = user(base, project, mailbox)
    writer = project.issue("writer")
    worker = project.issue("queue:notification_email")
    inbox = project.path + "/notifications"
    body = {"user_id":owner_id,"title":"طلب جاهز","body":"Your order is ready.\nOrder 42","email":True}
    header = {"Idempotency-Key":"order-42-ready"}
    writer.call("POST",inbox,body,headers=header,expect=(403,))
    owner.call("POST",inbox,body,headers=header,expect=(403,))
    notice = project.editor.call("POST",inbox,body,headers=header)
    assert project.editor.call("POST",inbox,body,headers=header)["id"] == notice["id"]
    project.editor.call("POST",inbox,{**body,"title":"changed"},headers=header,expect=(409,))
    project.editor.call("GET",inbox,expect=(403,))
    assert not stranger.call("GET",inbox)["items"]
    path = inbox + "/" + notice["id"] + "/read"
    stranger.call("POST",path,expect=(404,))
    assert owner.call("GET",inbox)["items"][0]["read_at"] is None
    seen = owner.call("POST",path)["read_at"]
    assert seen and owner.call("POST",path)["read_at"] == seen
    project.editor.call("POST",project.path+"/jobs",{"channel":"notification_email","payload":{}},headers=header,expect=(403,))

    messages = []
    delivered = threading.Event()
    class SMTP(socketserver.StreamRequestHandler):
        def handle(self):
            self.wfile.write(b"220 localhost ESMTP\r\n")
            while line := self.rfile.readline(2048):
                command = line.split(None,1)[0].upper()
                if command in (b"EHLO", b"HELO"):
                    self.wfile.write(b"250-localhost\r\n250 8BITMIME\r\n")
                elif command in (b"MAIL",b"RCPT"):
                    self.wfile.write(b"250 ok\r\n")
                elif command == b"DATA":
                    self.wfile.write(b"354 send message\r\n")
                    lines=[]
                    while (line := self.rfile.readline(8192)) not in (b".\r\n",b""):
                        lines.append(line)
                    messages.append(email.message_from_bytes(b"".join(lines),policy=email.policy.default))
                    self.wfile.write(b"250 accepted\r\n");delivered.set()
                elif command==b"QUIT":
                    self.wfile.write(b"221 bye\r\n");return
                else:
                    self.wfile.write(b"500 unsupported\r\n")

    with tempfile.TemporaryDirectory() as tmp:
        cert,key=Path(tmp)/"cert.pem",Path(tmp)/"key.pem"
        subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-days","1",
                        "-keyout",str(key),"-out",str(cert),"-subj","/CN=127.0.0.1",
                        "-addext","subjectAltName=IP:127.0.0.1"],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.load_cert_chain(cert,key)
        with socketserver.ThreadingTCPServer(("127.0.0.1",0),SMTP) as server:
            server.socket=context.wrap_socket(server.socket,server_side=True)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            env={**os.environ,"NEXUS_URL":base,"NEXUS_PROJECT_ID":project.path.rsplit("/",1)[1],"NEXUS_QUEUE_KEY":worker.token,
                 "NEXUS_NOTIFY_SMTP_ADDR":f"127.0.0.1:{server.server_address[1]}","NEXUS_NOTIFY_SMTP_FROM":"sender@example.test",
                 "NEXUS_NOTIFY_SMTP_CA_FILE":str(cert),"NEXUS_NOTIFY_SMTP_USER":"","NEXUS_NOTIFY_SMTP_PASSWORD":""}
            proc=subprocess.Popen([os.getenv("NEXUS_NOTIFY_BIN","./nexus-notify")],env=env)
            try:
                assert delivered.wait(12), "no authenticated TLS SMTP delivery"
                assert len(messages)==1
                msg=messages[0]
                assert str(msg["Message-ID"])==f'<{notice["id"]}@example.test>'
                assert str(msg["Subject"])==body["title"] and "Order 42" in msg.get_content()
                assert str(msg["To"]).endswith("@example.test")
            finally:
                proc.terminate();proc.wait(timeout=10);server.shutdown();thread.join()
    # Compete for the 200 row recipient quota from independent project connections.
    def send(i):
        client=Api(base,project.editor.token)
        try:
            return client.raw("POST",inbox,{**body,"email":False},headers={"Idempotency-Key":f"quota-{i}"})[0]
        finally:client.close()
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        statuses=list(pool.map(send,range(201)))
    assert statuses.count(200)==199 and statuses.count(409)==2, statuses
    page=owner.call("GET",inbox+"?limit=2")
    next_page=owner.call("GET",inbox+"?limit=2&cursor="+page["next_cursor"])
    assert {n["id"] for n in page["items"]}.isdisjoint(n["id"] for n in next_page["items"])
    print("PASS transactional notifications, private inboxes, read receipts, idempotency, concurrent recipient quotas and TLS SMTP worker")
if __name__=="__main__":
    parser=argparse.ArgumentParser();parser.add_argument("--base",default=os.getenv("NEXUS_URL","http://127.0.0.1:8080"));parser.add_argument("--mailbox",type=Path,required=True)
    args=parser.parse_args();run(args.base,args.mailbox)
