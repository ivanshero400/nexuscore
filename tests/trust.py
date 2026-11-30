"""Verify release signer rotation on a private, disposable PostgreSQL cluster."""
import argparse
import json
import os
import secrets
import socket
import subprocess
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from local_client import Api, Project


def run(args):
    secret = secrets.token_hex(32)
    token = secrets.token_hex(32)
    name = "nexus-trust-test-" + secrets.token_hex(6)
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for key in ("root", "old", "new"):
            subprocess.run([args.signer, "keygen", "-private", folder / (key+".key"),
                            "-public", folder / (key+".pub")], check=True)
        subprocess.run(["docker", "run", "-d", "--name", name, "-e", "POSTGRES_PASSWORD",
                        "-e", "POSTGRES_DB=nexus", "-p", "127.0.0.1::5432", "postgres:17-alpine"],
                       env={**os.environ, "POSTGRES_PASSWORD": secret}, check=True, stdout=subprocess.DEVNULL)
        try:
            port = subprocess.check_output(["docker", "port", name, "5432/tcp"], text=True).strip().rsplit(":", 1)[1]
            for _ in range(100):
                if subprocess.run(["docker", "exec", name, "pg_isready", "-q", "-h", "127.0.0.1", "-U", "postgres"]).returncode == 0:
                    break
                time.sleep(.1)

            @contextmanager
            def instance(managed):
                with socket.socket() as s:
                    s.bind(("127.0.0.1", 0))
                    api_port = s.getsockname()[1]
                base = f"http://127.0.0.1:{api_port}"
                env = {**os.environ, "NEXUS_LISTEN": f"127.0.0.1:{api_port}",
                       "NEXUS_ADMIN_TOKEN": token,
                       "NEXUS_DATABASE_URL": f"postgres://postgres:{secret}@127.0.0.1:{port}/nexus?sslmode=disable",
                       "NEXUS_RELEASE_PUBLIC_KEY_FILE": str(folder / "old.pub"),
                       "NEXUS_RELEASE_ROOT_KEY_FILE": str(folder/"root.pub") if managed else ""}
                proc = subprocess.Popen([args.server], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    for _ in range(100):
                        if proc.poll() is not None:
                            raise RuntimeError("Core failed to start")
                        try:
                            with urllib.request.urlopen(base+"/healthz", timeout=1):
                                break
                        except OSError:
                            time.sleep(.1)
                    else:
                        raise RuntimeError("Core readiness timed out")
                    yield base
                finally:
                    proc.terminate()
                    proc.wait(timeout=20)

            def trust(tag, gen, keys, root="root"):
                dest = folder / (tag+".json")
                cmd = [args.signer, "trust", "-private", folder/(root+".key"), "-generation", str(gen), "-out", dest]
                if not keys:
                    cmd.append("-revoke-all")
                for k in keys:
                    cmd += ["-public", folder/(k+".pub")]
                subprocess.run(cmd, check=True)
                return json.loads(dest.read_text())

            old_set = trust("one", 1, ["old"])
            overlap = trust("overlap", 2, ["old", "new"])
            new_set = trust("three", 3, ["new"])
            wrong_root = trust("untrusted", 4, ["old"], "new")
            conflicting = trust("conflict", 3, ["old", "new"])
            revoke = trust("halt", 4, [])
            with instance(True) as base:
                root = Api(base, token)
                dest = Project(base, token, "trust-target")
                dest.editor.call("POST", dest.path + "/freeze", {}, expect=(409,))
                dest.editor.call("POST", "/v1/release-trust", old_set, expect=(403,))
                root.call("POST", "/v1/release-trust", wrong_root, expect=(403,))
                root.call("POST", "/v1/release-trust", {**old_set, "generation":20}, expect=(403,))
                root.call("POST", "/v1/release-trust", old_set)
                root.call("POST", "/v1/release-trust", old_set)
                dest.editor.call("POST", dest.path+"/freeze", {})
                expected = dest.editor.call("GET", dest.path+"/schema")
                manifest = {"project": dest.path.rsplit("/",1)[1], "environment":"production",
                            "base_version":expected["version"], "base_digest":expected.get("digest",""),
                            "spec":{"resources":[]}, "expires_at": (datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()}
                source = folder/"manifest.json"
                source.write_text(json.dumps(manifest))
                envelopes = {}
                for signer in ("old","new"):
                    file = folder/(signer+"-release.json")
                    subprocess.run([args.signer, "sign", "-private", folder/(signer+".key"), "-manifest", source, "-out", file], check=True)
                    envelopes[signer] = json.loads(file.read_text())
                dest.deploy.call("POST", dest.path+"/releases", envelopes["new"], expect=(403,))
                root.call("POST", "/v1/release-trust", overlap)
                dest.deploy.call("POST", dest.path+"/releases", envelopes["old"])
                dest.deploy.call("POST", dest.path+"/releases", envelopes["new"])
                root.call("POST", "/v1/release-trust", new_set)
                root.call("POST", "/v1/release-trust", conflicting, expect=(409,))
                dest.deploy.call("POST", dest.path+"/releases", envelopes["old"], expect=(403,))
                dest.deploy.call("POST", dest.path+"/releases", envelopes["new"])
                deploy_key, project_path = dest.deploy.token, dest.path
            with instance(True) as base:
                root = Api(base, token)
                deploy = Api(base, deploy_key)
                root.call("POST", "/v1/release-trust", old_set, expect=(409,))
                deploy.call("POST", project_path+"/releases", envelopes["old"], expect=(403,))
                result = deploy.call("POST", project_path+"/releases", envelopes["new"])
                assert result["replayed"]
                root.call("POST", "/v1/release-trust", revoke)
                deploy.call("POST", project_path+"/releases", envelopes["new"], expect=(403,))
            with instance(False) as base:
                Api(base, deploy_key).call("POST", project_path+"/releases", envelopes["old"], expect=(403,))
        finally:
            subprocess.run(["docker", "rm", "-fv", name], stdout=subprocess.DEVNULL, check=True)
    print("PASS root authorization, key overlap policy, replacement, tamper/rollback rejection, restart persistence, emergency revocation, legacy fallback denial")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", required=True)
    parser.add_argument("--signer", required=True)
    run(parser.parse_args())
