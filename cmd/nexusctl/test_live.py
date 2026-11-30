"""Live CLI release acceptance. Creates and archives a loopback test project."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sdk" / "python"))
from nexuscore import NexusClient


def main():
    origin = os.environ["NEXUS_URL"]
    if urlsplit(origin).hostname != "127.0.0.1":
        sys.exit("This test requires a disposable loopback service.")
    root = NexusClient(origin, "provision", os.environ["NEXUS_ADMIN_TOKEN"])
    key_file = os.environ["NEXUS_SIGNING_KEY_FILE"]
    signer = os.getenv("NEXUS_SIGN_BIN", "nexus-sign")
    executable = os.getenv("NEXUSCTL_BIN", "nexusctl")
    project = root._request("POST", "/v1/projects", {"name": "CLI signed release acceptance"})
    try:
        env = {**os.environ, "NEXUS_PROJECT_ID": project["id"], "NEXUS_PROJECT_KEY": project["key"]}
        env.pop("NEXUS_ADMIN_TOKEN", None)
        env.pop("NEXUS_SIGNING_KEY_FILE", None)

        def cli(*args):
            result = subprocess.run([executable, *map(str, args)], env=env, check=True, stdout=subprocess.PIPE, text=True, timeout=20)
            return json.loads(result.stdout) if result.stdout else None

        with tempfile.TemporaryDirectory() as private_dir:
            work = Path(private_dir)
            spec, manifest, envelope = (work / name for name in ("products.yaml", "manifest.json", "release.json"))
            spec.write_text("resources:\n  - name: products\n    fields:\n      - name: title\n        type: text\n")
            assert cli("compile", spec)["resources"][0]["name"] == "products"
            assert "auth" in cli("guide")["topics"]
            assert cli("guide", "schemas")["requests"]
            plan = cli("plan", spec)
            assert plan["base_version"] == 0
            cli("apply", "-base", plan["base_version"], spec)
            assert cli("schema", "products")["version"] == 1
            core = NexusClient(origin, project["id"], project["key"])
            core.records("products", method="POST", data={"title": "still present"})
            state = core.freeze()
            spec.write_text(spec.read_text() + "      - name: note\n        type: text\n")
            cli("manifest", "-out", manifest, "-ttl", "1h", spec)
            m = json.loads(manifest.read_text())
            assert m["base_version"] == state["version"] and m["base_digest"] == state["digest"]
            assert m["environment"] == state["release_target"]
            subprocess.run([signer, "sign", "-private", key_file, "-manifest", manifest, "-out", envelope], check=True, timeout=10)
            deploy = NexusClient(origin, project["id"], project["deploy_key"])
            updated = deploy._request("POST", deploy._project_path + "/releases", json.loads(envelope.read_text()))
            assert updated["version"] == 2
            assert core.records("products", query={"fields":"title,note"}) == [{"title":"still present", "note":None}]
            print("Passed YAML compile, discovery, plan/apply, targeted schema, frozen target manifest, offline signature, deployment and data preservation.")
    finally:
        root._request("PATCH", "/v1/projects/" + project["id"], {"status":"archived"})


if __name__ == "__main__":
    main()
