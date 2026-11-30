#!/usr/bin/env python3
"""Exercise compose.trust.yaml with private, throwaway trust material and a fresh database."""

import argparse
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile

from local_client import Api, Project
from recovery_trust import TrustRecovery, require
from run_database_recovery import executable, loopback_port
from run_queue_recovery import local_docker


ROOT = Path(__file__).resolve().parents[1]


def run(signer):
    docker = local_docker()
    with tempfile.TemporaryDirectory(prefix="nx-trust-overlay-") as tmp:
        work = Path(tmp)
        for file in ("compose.yaml", "compose.trust.yaml"):
            shutil.copyfile(ROOT / file, work / file)
        trust = TrustRecovery(work, signer)
        (work / ".nexus").mkdir()
        static_key = work / ".nexus" / "release.pub"
        shutil.copyfile(work / "retired.pub", static_key)
        static_key.chmod(0o444)
        (work / "current.pub").chmod(0o444)
        project_name = "nx-trust-check-" + secrets.token_hex(8)
        token, port = secrets.token_hex(32), loopback_port()
        env = {**os.environ, "NEXUS_DB_PASSWORD": secrets.token_hex(32), "NEXUS_ADMIN_TOKEN": token,
               "NEXUS_PORT": str(port), "NEXUS_TRUST_ROOT_PUBLIC_PATH": str(work / "root.pub"),
               "NEXUS_TRUST_CHECKPOINT_PATH": str(work / "checkpoint.json")}

        def compose(*args, settings=env, timeout=90):
            return subprocess.run([*docker, "compose", "-p", project_name, "-f", "compose.yaml",
                                   "-f", "compose.trust.yaml", *args], cwd=work, env=settings,
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)

        try:
            for options, settings in (
                ([], {**env, "NEXUS_TRUST_ROOT_PUBLIC_PATH": str(work / "current.pub")}),
                (["-e", "NEXUS_RELEASE_TRUST_CHECKPOINT_FILE=/run/nexus/absent.json"], env),
                (["-e", "NEXUS_RELEASE_ROOT_KEY_FILE="], env),
            ):
                result = compose("run", "--rm", "--no-deps", "--pull", "never", "-T", *options,
                                 "core", settings=settings, timeout=25)
                require(result.returncode == 1 and b"release trust checkpoint initialization failed"
                        in result.stderr + result.stdout, "Invalid checkpoint configuration did not stop startup")
            result = compose("up", "-d", "--pull", "never", "--no-build", "--wait", "--wait-timeout", "75")
            require(result.returncode == 0, "Could not start the private checkpoint deployment")
            base = f"http://127.0.0.1:{port}"
            root = Api(base, token)
            try:
                require(root.call("GET", "/healthz") == {"status":"ok"}, "Fresh cluster did not become ready")
                project = Project(base, token, "trust-overlay")
                try:
                    freeze = project.path + "/freeze"
                    response = project.editor.call("POST", freeze, {}, expect=(409,))
                    require(response["error"]["code"] == "trust_reconciliation_required", "Expected initial trust fence")
                    installed = root.call("POST", "/v1/release-trust", trust.checkpoint)
                    require(installed["generation"] == 2, "Checkpoint installation failed")
                    require(project.editor.call("POST", freeze, {})["mode"] == "production", "Freeze failed")
                finally:
                    project.editor.close()
                    project.deploy.close()
            finally:
                root.close()
        finally:
            require(compose("down", "-v", "--remove-orphans").returncode == 0, "Private Compose cleanup failed")
    return {"invalid_startups_refused":3, "fresh_database_freeze_http":409, "installed_generation":2,
            "freeze_after_reconciliation":"production"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--signer", type=executable, required=True)
    print(json.dumps(run(parser.parse_args().signer), indent=2))
