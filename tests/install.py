#!/usr/bin/env python3
"""Persist a small probe through a full local Compose container recreation."""

import argparse
import json
import os
from pathlib import Path
import secrets
from uuid import uuid4

from local_client import Api, Project, admin_key


def seed(base, path, vault):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as saved:
        p = Project(base, admin_key(), "clean-install")
        p.provision({"resources":[{"name":"samples","fields":[{"name":"value","type":"text","required":True}]}]})
        writer = p.issue("writer")
        reader = p.issue("reader")
        value = str(uuid4())
        try:
            row = writer.call("POST", p.data("samples"), {"value":value})
            p.editor.call("POST", p.path + "/freeze", {})
            state = {"base":base, "record":p.data("samples",row["id"]), "schema":p.path + "/schema",
                     "key":reader.token, "expected":value}
            if vault:
                url = p.path + "/secrets"
                synthetic = secrets.token_urlsafe(32)
                entry = p.deploy.call("PUT", url + "/STRIPE_KEY", {"value":synthetic})
                if synthetic in json.dumps(entry) or entry["revision"] != 1:
                    raise AssertionError("Unexpected vault metadata")
                state.update({"vault_url":url, "deploy":p.deploy.token})
            json.dump(state, saved)
        finally:
            for client in (p.editor, p.deploy, writer, reader):
                client.close()
    print("PASS provisioned a frozen project and stored the disposable probe state")


def verify(base, path):
    state = json.loads(path.read_text())
    if state["base"] != base:
        raise ValueError("Probe was created for a different loopback origin")
    reader = Api(base, state["key"])
    try:
        row = reader.call("GET", state["record"])
        if row["value"] != state["expected"] or reader.call("GET", state["schema"])["mode"] != "production":
            raise AssertionError("Persisted content or frozen schema changed")
        if "vault_url" in state:
            deploy = Api(base, state["deploy"])
            try:
                entries = deploy.call("GET", state["vault_url"])
                if len(entries) != 1 or entries[0]["name"] != "STRIPE_KEY" or entries[0]["revision"] != 1:
                    raise AssertionError("Vault metadata changed across restart")
            finally:
                deploy.close()
            print("PASS Compose vault configuration and persisted credential metadata")
    finally:
        reader.close()
    print("PASS restored data, read credential and frozen state")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("seed","verify"))
    parser.add_argument("--state", type=Path, required=True, help="Private temporary file for this local test project")
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    parser.add_argument("--vault", action="store_true", help="Also seed a disposable encrypted credential when using the Compose vault override")
    args = parser.parse_args()
    if args.phase == "seed":
        seed(args.base, args.state, args.vault)
    else:
        verify(args.base, args.state)
