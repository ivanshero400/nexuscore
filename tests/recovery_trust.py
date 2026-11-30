"""Offline signing authority and checks for a database restored behind its trust checkpoint."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import subprocess


POLICY_URL = "/v1/release-trust"


def require(ok, message):
    if not ok:
        raise AssertionError(message)


def rejected(api, path, token, body, status, code):
    reply = api.call("POST", path, token, body, expected=status)
    require(reply.get("error", {}).get("code") == code, f"Expected {code} from {path}")


class TrustRecovery:
    def __init__(self, folder, signer):
        self.folder = folder
        self.signer = signer
        for name in ("root", "retired", "current"):
            self.command("keygen", "-private", folder/(name + ".key"), "-public", folder/(name + ".pub"))
        self.first = self.policy_file("initial", 1, "retired")
        self.checkpoint = self.policy_file("checkpoint", 2, "current")
        self.conflicting = self.policy_file("fork", 2, "retired")
        self.forward = self.policy_file("forward", 3, "current")
        # These two files are public; only individually mounted files enter the test core.
        (self.folder/"root.pub").chmod(0o444)
        (self.folder/"checkpoint.json").chmod(0o444)

    def command(self, *args):
        subprocess.run([self.signer, *args], check=True, timeout=15,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def policy_file(self, label, generation, key):
        target = self.folder/(label + ".json")
        self.command("trust", "-private", self.folder/"root.key", "-generation", str(generation),
                     "-public", self.folder/(key+".pub"), "-out", target)
        return json.loads(target.read_text())

    def core_args(self, restored):
        args = ["-e", "NEXUS_RELEASE_ROOT_KEY_FILE=/run/root.pub",
                "-v", f"{self.folder/'root.pub'}:/run/root.pub:ro"]
        if restored:
            args += ["-e", "NEXUS_RELEASE_TRUST_CHECKPOINT_FILE=/run/trust-checkpoint.json",
                     "-v", f"{self.folder/'checkpoint.json'}:/run/trust-checkpoint.json:ro"]
        return args

    def package(self, project_id, state, spec, signer_name, label):
        inp, out = self.folder/(label+"-manifest.json"), self.folder/(label+"-envelope.json")
        inp.write_text(json.dumps({"project":project_id, "environment":"production",
                                   "base_version":state["version"], "base_digest":state["digest"],
                                   "expires_at":(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                                   "spec":spec}))
        self.command("sign", "-private", self.folder/(signer_name+".key"), "-manifest", inp, "-out", out)
        return json.loads(out.read_text())

    def install(self, api, admin, policy):
        receipt = api.call("POST", POLICY_URL, admin, policy)
        require(receipt["generation"] == policy["generation"] and receipt["active_signers"] == 1,
                "Unexpected managed release-trust installation receipt")
        return receipt

    def prepare_releases(self, api, project, state):
        path = "/v1/projects/" + project["id"]
        # Confirm the original signer really has release authority before the backup.
        self.accepted_old = self.package(project["id"], state, state["spec"], "retired", "baseline")
        api.call("POST", path+"/releases", project["deploy_key"], self.accepted_old)
        original = api.call("GET", path+"/schema", project["key"])
        replay = api.call("POST", path+"/releases", project["deploy_key"], self.accepted_old)
        require(replay == {"version":original["version"], "replayed":True}, "Generation-one signer did not deploy")
        self.desired = deepcopy(original["spec"])
        self.desired["resources"].append({"name":"release_notes", "fields":[{"name":"note", "type":"text"}]})
        self.retired_update = self.package(project["id"], original, self.desired, "retired", "old-update")
        self.current_update = self.package(project["id"], original, self.desired, "current", "new-update")
        rejected(api, path+"/releases", project["deploy_key"], self.current_update, 403, "invalid_release")
        return original

    def retire_after_dump(self, api, admin, project):
        self.source_checkpoint = self.install(api, admin, self.checkpoint)
        releases = "/v1/projects/" + project["id"] + "/releases"
        for envelope in (self.accepted_old, self.retired_update):
            rejected(api, releases, project["deploy_key"], envelope, 403, "invalid_release")

    def reconcile(self, api, admin, project, original, read_data):
        path = "/v1/projects/" + project["id"]
        editor, deploy = project["key"], project["deploy_key"]
        releases = path + "/releases"
        require(api.call("GET", path+"/schema", editor) == original, "Stale restore lost its frozen schema")
        read_data()
        for package in (self.accepted_old, self.retired_update, self.current_update):
            rejected(api, releases, deploy, package, 409, "trust_reconciliation_required")
        for unauthorized in (editor, deploy):
            rejected(api, POLICY_URL, unauthorized, self.checkpoint, 403, "forbidden")
        for insufficient in (self.first, self.conflicting):
            rejected(api, POLICY_URL, admin, insufficient, 409, "trust_reconciliation_required")
        require(api.call("GET", path+"/schema", editor) == original, "A blocked release changed the schema")
        receipt = self.install(api, admin, self.checkpoint)
        require(receipt == self.source_checkpoint, "Restored policy differs from the source checkpoint")
        rejected(api, releases, deploy, self.retired_update, 403, "invalid_release")
        rejected(api, releases, deploy, self.accepted_old, 403, "invalid_release")
        rejected(api, releases, editor, self.current_update, 403, "forbidden")
        applied = api.call("POST", releases, deploy, self.current_update)
        version = original["version"] + 1
        require(applied["version"] == version and applied["spec"] == self.desired and applied["mode"] == "production",
                "Restored core did not apply the authorized schema change")
        replay = api.call("POST", releases, deploy, self.current_update)
        require(replay == {"replayed":True,"version":version}, "Authorized release replay changed its receipt")
        require(api.call("GET", path+"/schema", editor) == applied, "Release replay changed the resulting schema")
        read_data()
        self.install(api, admin, self.forward)
        rejected(api, releases, deploy, self.retired_update, 403, "invalid_release")
        require(api.call("POST", releases, deploy, self.current_update) == replay,
                "Forward trust policy failed to authorize the retained signer")
        return {"dump_generation":1, "source_post_dump_generation":2, "external_checkpoint_generation":2,
                "external_checkpoint_digest":receipt["digest"], "checkpoint_mounted_read_only":True,
                "stale_restore_release_http":409, "stale_restore_error":"trust_reconciliation_required",
                "stale_and_forked_policy_http":409, "project_policy_install_http":403,
                "retired_signer_http":403, "stale_receipt_blocked":True, "restored_generation":2,
                "forward_generation":3, "release_replayed":True, "schema_version_after_release":version,
                "data_verified_before_and_after_reconciliation":True}
