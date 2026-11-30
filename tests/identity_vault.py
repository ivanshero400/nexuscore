#!/usr/bin/env python3
"""Exercise end-user access and the encrypted credential API on a local core."""

import argparse
import json
import secrets
from pathlib import Path
from uuid import uuid4

from local_client import Api, Project, admin_key


def run(base, mailbox):
    root = Api(base, admin_key())
    project = Project(base, root.token, "identity-vault")
    second = Project(base, root.token, "identity-isolation")
    guest = Api(base)
    clients = [root, project.deploy, project.editor, second.deploy, second.editor, guest]
    auth = project.path + "/auth/"
    resource = {"name": "notes", "owner_field": "owner", "fields": [
        {"name": "owner", "type": "uuid", "required": True, "private": True},
        {"name": "text", "type": "text", "required": True},
        {"name": "parent", "type": "uuid", "references": "notes"},
    ]}
    try:
        project.provision({"resources": [resource]})
        for name in ("email", "oauth", "phone", "passkeys"):
            assert guest.call("GET", auth + "instructions?method=" + name)["steps"]

        def magic_account():
            email = f"user-{uuid4().hex}@example.test"
            assert guest.call("POST", auth + "magic", {"email": email})["accepted"]
            message = None
            for path in mailbox.glob("identity-*.json"):
                item = json.loads(path.read_bytes())
                if item["to"] == email and item["project"] == project.path.rsplit("/", 1)[1]:
                    message = item
                    break
            if message is None:
                raise AssertionError("The local mailbox did not receive this project's challenge")
            payload = {"token": message["token"]}
            session = guest.call("POST", auth + "verify", payload)
            guest.call("POST", auth + "verify", payload, expect=(401,))
            client = Api(base, session["access_token"])
            clients.append(client)
            assert client.call("GET", auth + "me")["id"] == session["user"]["id"]
            return client

        owner = magic_account()
        neighbour = magic_account()
        note = owner.call("POST", project.data("notes"), {"text": "private note"})
        assert "owner" not in note
        assert neighbour.call("GET", project.data("notes")) == []
        neighbour.call("PATCH", project.data("notes", note["id"]), {"text": "elsewhere"}, expect=(404,))
        neighbour.call("POST", project.data("notes"), {"text": "other", "parent": note["id"]}, expect=(400,))
        owner.call("GET", second.path + "/auth/me", expect=(401,))
        owner.call("GET", project.path + "/secrets", expect=(403,))
        project.editor.call("GET", project.path + "/secrets", expect=(403,))
        key = secrets.token_urlsafe(32)
        result = project.deploy.call("PUT", project.path + "/secrets/STRIPE_KEY", {"value": key})
        assert result["revision"] == 1 and key not in json.dumps(result)
        listed = project.deploy.call("GET", project.path + "/secrets")
        assert listed[0]["name"] == "STRIPE_KEY" and key not in json.dumps(listed)
        assert second.deploy.call("GET", second.path + "/secrets") == []
        project.deploy.call("PUT", project.path + "/secrets/LIVE", {"value": "true"}, expect=(400,))
        result = project.deploy.call("PUT", project.path + "/secrets/STRIPE_KEY", {"value": secrets.token_urlsafe(32)})
        assert result["revision"] == 2
        assert project.deploy.call("DELETE", project.path + "/secrets/STRIPE_KEY")["removed"]
        assert project.deploy.call("GET", project.path + "/secrets") == []
        owner.call("POST", auth + "logout", {})
        owner.call("GET", project.data("notes"), expect=(401,))
    finally:
        for client in clients:
            client.close()
    print("PASS HTTP magic-link login, one-time exchange, row ownership, cross-project isolation, logout, vault authorization, metadata-only reads and credential rotation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    parser.add_argument("--mailbox", required=True, type=Path, help="The server's private local-development mailbox directory")
    args = parser.parse_args()
    run(args.base, args.mailbox)
