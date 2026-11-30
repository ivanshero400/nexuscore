"""Exercise private attachments on a disposable local NexusCore instance."""
import concurrent.futures
import http.client
import json
import os

from local_client import Project, admin_key, local_address


def request(address, key, method, path, body=None):
    connection = http.client.HTTPConnection(*address, timeout=20)
    try:
        connection.request(method, path, body=body, headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/octet-stream",
        })
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def main():
    base = os.getenv("NEXUS_URL", "http://127.0.0.1:8080")
    addr = local_address(base)
    project = Project(base, admin_key(), "files")
    foreign = Project(base, admin_key(), "files-foreign")
    writer = project.issue("writer")
    reader = project.issue("reader")
    collection = project.path + "/files"
    payload = b"col1,col2\n1,2\n"
    create = collection + "?name=report.csv"
    status, _, raw = request(addr, writer.token, "POST", create, payload)
    assert status == 200, status
    obj = json.loads(raw)
    path = collection + "/" + obj["id"]
    assert obj["size"] == len(payload)
    assert json.loads(request(addr, writer.token, "POST", create, payload)[2]) == obj
    status, headers, body = request(addr, reader.token, "GET", path)
    assert status == 200 and body == payload
    assert headers["Content-Disposition"].startswith("attachment")
    assert headers["Content-Type"] == "application/octet-stream"
    assert request(addr, reader.token, "DELETE", path)[0] == 403
    assert request(addr, foreign.editor.token, "GET", path)[0] == 403
    assert request(addr, foreign.editor.token, "GET", foreign.path + "/files/" + obj["id"])[0] == 404
    assert request(addr, project.deploy.token, "GET", path)[0] == 403
    assert request(addr, writer.token, "POST", create, b"x" * (1048576 + 1))[0] == 413
    assert request(addr, writer.token, "DELETE", path)[0] == 200

    # Each worker competes for the same project quota, using an independent connection.
    def upload(arg):
        i, size = arg
        return request(addr, writer.token, "POST", collection + f"?name=blob{i}.bin", b"x" * size)[0]

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        status = list(pool.map(upload, ((i, 1048576) for i in range(20))))
    assert status.count(200) == 16 and status.count(409) == 4, status
    listed = json.loads(request(addr, reader.token, "GET", collection)[2])
    assert len(listed) == 16 and sum(o["size"] for o in listed) == 16 * 1048576
    for obj in listed:
        assert request(addr, writer.token, "DELETE", collection + "/" + obj["id"])[0] == 200
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        status = list(pool.map(upload, ((i, 1) for i in range(132))))
    assert status.count(200) == 128 and status.count(409) == 4, status
    assert len(json.loads(request(addr, reader.token, "GET", collection)[2])) == 128
    print("PASS file upload/retry/list/download/delete, role and project isolation, concurrent byte and count quotas")


if __name__ == "__main__":
    main()
