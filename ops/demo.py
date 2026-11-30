#!/usr/bin/env python3
"""Provision a local example once and launch its independent console."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk/python"))
from nexuscore import NexusClient

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("example", nargs="?", choices=["store","booking","rides","social","knowledge"], default="store")
    parser.add_argument("--port", type=int, default=7878)
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    directory = Path(os.getenv("NEXUS_DEMO_STATE_DIR", str(ROOT / ".nexus")))
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    url = os.getenv("NEXUS_URL", "http://127.0.0.1:8080")
    if urlsplit(url).hostname not in {"localhost","127.0.0.1","::1"}:
        sys.exit("Choose a loopback NexusCore instance for the demo")
    path = directory / (args.example + "-access.json")
    # Two first invocations cannot allocate competing projects.
    import fcntl
    with (directory / "demo.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            info = json.loads(path.read_text())
            if info["origin"] != url:
                sys.exit("The saved example belongs to another local instance")
        else:
            token = os.getenv("NEXUS_ADMIN_TOKEN")
            if not token and (ROOT / ".env").is_file():
                token = next((s.partition("=")[2] for s in (ROOT / ".env").read_text().splitlines() if s.startswith("NEXUS_ADMIN_TOKEN=")), None)
            if not token:
                sys.exit("Set NEXUS_ADMIN_TOKEN for the first demo run")
            bootstrap = NexusClient(url, "bootstrap", token)
            info = bootstrap._request("POST", "/v1/projects", {"name": "NexusCore demo / " + args.example}, idempotency_key="local_demo_" + args.example)
            info["origin"] = url
            temp = directory / (path.name + ".tmp")
            with temp.open("w") as dest:
                json.dump(info, dest)
                dest.flush()
                os.fsync(dest.fileno())
            temp.replace(path)
        client = NexusClient(url, info["id"], info["key"])
        if client.schema()["version"] == 0:
            manifest = json.loads((ROOT / "examples" / args.example / "spec.json").read_text())
            client._request("POST", client._project_path + "/schema/plan", {"base_version": 0, "spec": manifest})
            client._request("POST", client._project_path + "/schema", {"base_version": 0, "spec": manifest})
        print("Project", info["id"], "is ready at", url, flush=True)
    if not args.prepare_only:
        env = {k:v for k,v in os.environ.items() if not k.startswith("NEXUS_")}
        env.update(NEXUS_URL=url, NEXUS_PROJECT_ID=info["id"], NEXUS_PROJECT_KEY=info["key"])
        subprocess.run([sys.executable, str(ROOT/"dashboard/server.py"), "--port", str(args.port)], env=env, check=True)
if __name__ == "__main__":
    main()
