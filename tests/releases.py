#!/usr/bin/env python3
"""Exercise an offline-signed schema update over the real local production HTTP route."""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from local_client import Api, Project, admin_key


def verify(condition, message):
    if not condition:
        raise AssertionError(message)


def run(args):
    project = Project(args.base, admin_key(), "release")
    spec = {"resources": [{"name": "products", "fields": [{"name": "title", "type": "text", "required": True}]}]}
    project.provision(spec)
    original = project.editor.call("POST", project.data("products"), {"title": "preserved"})
    try:
        project.editor.call("POST", project.path + "/freeze", {})
        state = project.editor.call("GET", project.path + "/schema")
        verify(state["mode"] == "production", "Promotion did not freeze the project")
        version = state["version"]
        spec["resources"][0]["fields"].append({"name": "summary", "type": "text"})
        project.editor.call("POST", project.path + "/schema", {"spec": spec, "base_version": version}, expect=(403, 409, 423))
        expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            key = Path(args.private_key)
            other_key = directory / "untrusted.key"
            subprocess.run([args.signer, "keygen", "-private", str(other_key), "-public", str(directory / "untrusted.pub")], check=True)
            project_id = project.path.rsplit("/", 1)[1]
            manifest = {"project": project_id, "environment": "production", "base_version": version, "base_digest": state["digest"], "spec": spec, "expires_at": expires}

            def sign(label, signing_key, **changes):
                source = directory / f"{label}.json"
                target = directory / f"{label}.signed.json"
                source.write_text(json.dumps({**manifest, **changes}), encoding="utf-8")
                subprocess.run([args.signer, "sign", "-private", str(signing_key), "-manifest", str(source), "-out", str(target)], check=True)
                return json.loads(target.read_text())

            path = project.path + "/releases"
            signed = sign("correct", key)
            for envelope in (
                manifest,
                {**signed, "sha256": "0" * 64},
                sign("wrong-key", other_key),
                sign("wrong-project", key, project="other-project"),
                sign("wrong-environment", key, environment="development"),
                sign("wrong-base", key, base_version=version + 1),
                sign("wrong-digest", key, base_digest="0" * 64),
            ):
                project.deploy.call("POST", path, envelope, expect=(400, 403, 409, 422))
            project.editor.call("POST", path, signed, expect=(403,))
            state = project.editor.call("GET", project.path + "/schema")
            verify(state["version"] == version, "A rejected package mutated project state")
            project.deploy.call("POST", path, signed)
            state = project.editor.call("GET", project.path + "/schema")
            verify(state["version"] == version + 1 and state["mode"] == "production", "Signed promotion failed")
            row = project.editor.call("GET", project.data("products", original["id"]))
            verify(row["title"] == "preserved" and row.get("summary") is None, "Migration changed the existing record")
            project.editor.call("PATCH", project.data("products", original["id"]), {"summary": "signed release"})
            receipt = project.deploy.call("POST", path, signed, expect=(200,))
            verify(receipt == {"version": version + 1, "replayed": True}, "Exact replay lost its original receipt")
            state = project.editor.call("GET", project.path + "/schema")
            verify(state["version"] == version + 1, "Replayed release advanced the schema")
            root = Api(args.base, admin_key())
            staging = root.call("POST", project.path + "/environments", {"environment": "staging"})
            stage_path = "/v1/projects/" + staging["id"]
            stage_editor, stage_deploy = Api(args.base, staging["key"]), Api(args.base, staging["deploy_key"])
            stage_editor.call("POST", stage_path + "/freeze", {})
            binding = {"project": staging["id"], "base_version": 0, "base_digest": ""}
            stage_deploy.call("POST", stage_path + "/releases", sign("target-rejected", key, **binding), expect=(403,))
            stage_deploy.call("POST", stage_path + "/releases", sign("stage", key, environment="staging", **binding))
            verify(stage_editor.call("GET", stage_path + "/schema")["version"] == 1, "Signed staging release failed")
            root.call("PATCH", stage_path, {"status": "archived"})
            print(f"PASS offline signature, target binding, rejected packages, preserved data, replay: {project_id}")
    finally:
        project.editor.close()
        project.deploy.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    parser.add_argument("--signer", default="nexus-sign", help="Local nexus-sign executable")
    parser.add_argument("--private-key", required=True, help="Disposable test key corresponding to the service's configured public key")
    run(parser.parse_args())
