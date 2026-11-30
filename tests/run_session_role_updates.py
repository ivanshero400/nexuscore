#!/usr/bin/env python3
"""Verify signed changes to account roles, role retirement, restart and portable import through local HTTP."""

import argparse
from contextlib import closing, ExitStack
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory

from local_client import Api, Project
from release_recovery import audit, receipt, release, sign
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_session_roles import definition, member


def run(core, signer):
    with TemporaryDirectory(prefix="nexus-role-releases-") as tmp, ExitStack() as stack:
        directory = Path(tmp)
        private, public = directory / "authority.key", directory / "authority.pub"
        subprocess.run([signer, "keygen", "-private", private, "-public", public],
                       stdout=subprocess.DEVNULL, check=True, timeout=10)
        fixture = stack.enter_context(private_database_core(core, release_public_key=public))
        base = fixture.base

        def client(token, url):
            return stack.enter_context(closing(Api(url, token)))

        def project(name):
            p = Project(base, fixture.admin, name)
            stack.callback(p.editor.close)
            stack.callback(p.deploy.close)
            return p

        shop, occupied, fresh = [project(name) for name in ("role-publisher", "occupied-import", "fresh-import")]
        initial = definition(True)
        shop.provision(initial)
        initial_state = shop.editor.call("POST", shop.path + "/freeze", {})
        project_id = shop.path.rsplit("/", 1)[1]
        ids = [p.path.rsplit("/", 1)[1] for p in (shop, occupied, fresh)]
        setup, _ = fixture.start_passkey_replica(ids, "https://localhost:9443", directory)
        uid, (buyer, peer) = member(stack, setup, directory, shop, base)
        occupied_uid, _ = member(stack, setup, directory, occupied, base)
        grant = shop.path + "/users/" + uid + "/role"
        bound = {"user_id": uid, "role": "seller"}
        unbound = {"user_id": uid, "role": None}
        book = shop.editor.call("POST", shop.data("listings"),
                                {"owner": uid, "title": "Map Reader", "seller_note": "editorial copy", "active": True})
        record = shop.data("listings", book["id"])
        editor = shop.editor
        bundle = editor.call("GET", shop.path + "/export")
        verify(editor.call("PUT", grant, {"role": "seller"}) == bound and
               buyer.call("GET", record).get("seller_note") == "editorial copy", "Initial role grant did not take effect")

        # An account assignment must leave the complete portable JSON document unchanged.
        verify(editor.call("GET", shop.path + "/export") == bundle and isinstance(bundle["spec"], dict) and
               bundle["spec"] == initial_state["spec"], "Portable definition or identity boundary changed")
        rejection = occupied.editor.call("POST", occupied.path + "/import", bundle, expect=(409,))
        verify(rejection["error"]["code"] == "target_not_empty" and
               occupied.editor.call("GET", occupied.path + "/users/" + occupied_uid + "/role")["role"] is None,
               "Import into the registered target altered account state")
        imported = fresh.editor.call("POST", fresh.path + "/import", bundle)
        verify(imported["digest"] == initial_state["digest"], "Fresh import changed the canonical digest")
        foreign_binding = fresh.editor.call("GET", fresh.path + "/users/" + uid + "/role", expect=(404,))
        verify(foreign_binding["error"]["code"] == "not_found", "Transfer copied a source identity")
        fresh_uid, (fresh_user, _) = member(stack, setup, directory, fresh, base)
        verify(fresh.editor.call("GET", fresh.path + "/users/" + fresh_uid + "/role")["role"] is None,
               "A newly verified import-target account inherited a grant")
        fresh_user.call("GET", fresh.data("listings"), expect=(403,))

        observed = []
        path = shop.path + "/schema"
        versions = {initial_state["version"]: initial_state["spec"]}

        def publish(label, target, review):
            before = editor.call("GET", path)
            assignment = editor.call("GET", grant)
            plan = editor.call("POST", path + "/plan", {"base_version": before["version"], "spec": target})
            verify(plan.get("session_access_review") == review and plan["requires_signed_release"] and
                   editor.call("GET", grant) == assignment, label + ": dry run changed state or reported wrong impact")
            envelope = sign(signer, private, directory, label, project_id, before, target)
            status, installed = release(base, shop, envelope)
            version = before["version"] + 1
            verify(status == 200 and installed["version"] == version and installed["digest"] == plan["digest"],
                   label + ": signed publication was not installed as planned")
            events = audit(editor, shop)
            receipt(release(base, shop, envelope), version, label)
            verify(audit(editor, shop) == events, label + ": identical release added an audit event")
            historical = editor.call("GET", shop.path + f"/versions/{version}")
            verify(isinstance(historical["spec"], dict) and historical["spec"] == installed["spec"] and
                   historical["digest"] == installed["digest"], label + ": historical definition is not canonical")
            versions[version] = historical["spec"]
            observed.append({"change": label, "version": version, "signed_replay": True, "plan": review})

        narrow = deepcopy(initial)
        narrow["policies"]["seller"]["listings"]["fields"] = ["title"]
        publish("narrow", narrow, None)
        verify(editor.call("GET", grant) == bound and buyer.call("GET", record) == {"id": book["id"], "title": book["title"]}
               and peer.call("GET", record) == buyer.call("GET", record), "Existing session retained an old field projection")
        without = deepcopy(narrow)
        del without["policies"]["seller"]
        publish("retire", without, {"revoked_roles": ["seller"]})
        verify(editor.call("GET", grant) == unbound, "Removing the alias did not retire the assignment")
        peer.call("GET", record, expect=(403,))
        publish("restore_alias", narrow, None)
        buyer.call("GET", record, expect=(403,))

        # Reuse the same bearer token after the original process has exited and a new process has started.
        fixture.process.terminate()
        verify(fixture.process.wait(timeout=25) == 0, "Publishing API did not stop cleanly")
        base, process = fixture.start_replica()
        editor = client(shop.editor.token, base)
        buyer = client(buyer.token, base)
        verify(editor.call("GET", grant) == unbound, "Restart resurrected a retired grant")
        buyer.call("GET", record, expect=(403,))
        verify(editor.call("PUT", grant, {"role": "seller"}) == bound and buyer.call("GET", record)["id"] == book["id"],
               "Explicit reassignment did not restore allowed access")
        legacy = deepcopy(narrow)
        del legacy["session_access"]
        publish("owner_mode", legacy, {"mode_change": "restore_owner_access", "clear_all_assignments": True})
        verify(editor.call("GET", grant) == unbound and buyer.call("GET", record).get("seller_note") == "editorial copy",
               "Disabling the mode did not clear memberships and restore legacy owner access")
        publish("require_role", narrow, {"mode_change": "require_assignment"})
        buyer.call("GET", record, expect=(403,))
        verify(editor.call("GET", grant) == unbound, "Re-enabling the mode resurrected an assignment")
        for version, spec in versions.items():
            verify(editor.call("GET", shop.path + f"/versions/{version}")["spec"] == spec, "A historical definition changed")
        history = audit(editor, shop)
        verify(history["account_role.pruned seller count=1"] == 2 and history["release.applied"] == len(observed),
               "Audit did not distinguish retirement, disabling and release replay")
        verify(process.poll() is None and client(None, base).call("GET", "/healthz") == {"status": "ok"}, "Final health failed")
        return fixture.serialize_report({
            "result": "passed", "completed_utc": datetime.now(timezone.utc).isoformat(),
            "core_sha256": hashlib.sha256(Path(core).read_bytes()).hexdigest(),
            "signer_sha256": hashlib.sha256(Path(signer).read_bytes()).hexdigest(), "signed_updates": observed,
            "retired_alias_after_restart_http": 403, "reenabled_without_assignment_http": 403,
            "owner_mode_restored_private_row": True, "prune_audit_count": 2,
            "historical_definitions_checked": len(versions), "occupied_import_http": 409,
            "source_identity_lookup_on_fresh_import_http": 404, "fresh_import_account_data_http": 403,
        })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--signer", required=True, type=executable)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    report = run(args.core, args.signer)
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
