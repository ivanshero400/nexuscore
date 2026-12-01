#!/usr/bin/env python3
"""Restore real backups across an offline-signed revision while native inventory stays held."""
import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import signal
import subprocess
import tempfile
from uuid import uuid4

from recovery import ROOT, approved_source_keys, cmd
from recovery_trust import require
from release_recovery import sign
from run_laravel_inventory import WORKFLOW, completed, denied
from run_queue_recovery import executable, interrupt
from run_restored_handoffs import export_handoff, provision
from run_restored_sessions import await_http, run_private_restore


def trial(src, admin, backup, restore, *, signer, folder, key):
    shop = provision(src, admin, "guarded-revision", 19)
    original_key = str(uuid4())
    sale = completed(shop.reserve(src, 4, original_key), shop.item)
    reservation_path = shop.path + "/data/reservations/" + sale
    original_row = src.call("GET", reservation_path, shop.editor)
    require(original_row == {"id": sale, "book_id": shop.item, "quantity": 4}, "Unexpected original reservation")
    old = export_handoff(src, shop, 15)
    require(completed(shop.reserve(src, 4, original_key), shop.item) == sale, "Held source lost its original receipt")
    before = backup()
    before = before.rename(before.with_name("before-guarded-update.sql"))
    desired = deepcopy(shop.schema["spec"])
    books = next(r for r in desired["resources"] if r["name"] == "books")
    books["fields"].append({"name": "seller_memo", "type": "text", "private": True})
    binding = {k: old[k] for k in ("generation", "fence_id")}
    envelope = sign(signer, key, folder, "guarded", shop.project, shop.schema, desired, write_fence=binding)
    updated = src.call("POST", shop.path + "/releases", shop.deploy, envelope)
    require(updated["version"] == old["definition_version"] + 1, "Guarded native revision was not committed")
    # Native record idempotency includes the installed schema version. Read the
    # purchase by its stable ID after an upgrade to reconcile the old request.
    denied(shop.reserve(src, 4, original_key), 409, "idempotency_conflict")
    new = export_handoff(src, shop, 15, previous=old)
    link = src.call("GET", shop.path + "/write-fence/continuity", shop.editor)
    require(new.get("format") == "nexuscore.inventory-handoff.v2" and new.get("continuity") == link
            and link["release_sha256"] == envelope["sha256"], "Exported receipt did not identify the committed edge")
    after = backup()
    keys = approved_source_keys(src, shop.path, shop.editor, "editor", "operation:" + WORKFLOW)
    failures = {
        "previous_capture_with_latest_backup": restore(keys, snapshot=after, handoffs=old, expect_handoff_refusal=True),
        "new_capture_with_previous_backup": restore(keys, snapshot=before, handoffs=new, expect_handoff_refusal=True),
    }
    other = deepcopy(new)
    other["continuity"]["release_sha256"] = hashlib.sha256(b"unrelated local release").hexdigest()
    failures["unrelated_signed_manifest_digest"] = restore(keys, snapshot=after, handoffs=other, expect_handoff_refusal=True)

    recovered = restore(keys, snapshot=after, handoffs=new)
    expected = src.call("GET", shop.path + "/write-fence", shop.editor)
    for restart in (False, True):
        if restart:
            cmd(["docker", "restart", recovered.container])
            await_http(recovered)
        require(shop.fence(recovered) == expected and expected["active"] is True
                and recovered.call("GET", shop.path + "/write-fence/continuity", shop.editor) == link,
                "Recovered database changed the source writer or its signed revision link")
        schema = recovered.call("GET", shop.path + "/schema", shop.editor)
        require(schema["digest"] == updated["digest"] and schema["version"] == updated["version"]
                and schema["spec"] == desired, "Recovered schema differs from the authorized revision")
        receipt = recovered.call("GET", shop.path + "/releases/" + envelope["sha256"], shop.editor)
        require(receipt == {"sha256": envelope["sha256"], "version": updated["version"]},
                "Restored release receipt does not match the signed manifest")
        require(recovered.call("GET", reservation_path, shop.editor) == original_row, "Historical reservation changed")
        denied(shop.reserve(recovered, 4, original_key), 409, "idempotency_conflict")
        denied(shop.reserve(recovered, 1, str(uuid4())), 409, "project_write_fenced")
        require(shop.balance(recovered) == 15, "Stock changed while the native writer was held")

    # Model loss of the continuity row on the isolated recovery copy. Its active fence,
    # signed receipt, definitions, original stock and all native write triggers remain.
    database = recovered.database_container
    require(database == recovered.recovery_project + "-db-1" and database.startswith("nexus-restore-"),
            "Expected a dedicated restored database")
    result = cmd(["docker", "exec", "-i", "--user", "postgres", database, "psql", "-X", "-qAt",
                  "--set", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "nx_" + shop.project],
                 data=b"DELETE FROM nexus.write_fence_revisions RETURNING generation;")
    require(result.stdout.strip() == str(new["generation"]).encode(), "Failed to remove one fixture edge")
    incomplete = backup(recovered)
    failures["missing_durable_link_with_current_capture"] = restore(keys, snapshot=incomplete, handoffs=new,
                                                                   expect_handoff_refusal=True)
    require(src.call("GET", shop.path + "/write-fence/continuity", shop.editor) == link and shop.balance(src) == 15,
            "The independent original source changed")
    return {"status": "passed", "official_backups": 3, "official_restore_attempts": 5,
            "former_definition_version": old["definition_version"], "current_definition_version": updated["version"],
            "old_fence_generation": old["generation"], "new_fence_generation": new["generation"],
            "release_sha256": envelope["sha256"], "refused_recoveries": failures,
            "current_receipt_restored": True, "proof_returned_by_http_after_restart": True,
            "original_reservation_read_by_id": True, "old_native_request_after_revision_http": 409, "new_native_sale_http": 409,
            "restored_units": 15, "source_units": 15}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--core", type=executable, required=True)
    cli.add_argument("--signer", type=executable, required=True)
    cli.add_argument("--ops-dir", type=Path, default=ROOT / "ops")
    cli.add_argument("--go", default="go")
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    with tempfile.TemporaryDirectory(prefix="nexus-restore-guarded-release-") as tmp:
        folder = Path(tmp)
        key, public = folder / "signer.key", folder / "signer.pub"
        subprocess.run([args.signer, "keygen", "-private", key, "-public", public], check=True, timeout=15)
        def scenario(src, admin, backup, restore):
            return trial(src, admin, backup, restore, signer=args.signer, folder=folder, key=key)
        report = run_private_restore(args.core, args.ops_dir.resolve(), args.go, scenario, release_public_key=public)
        report["signer_sha256"] = hashlib.sha256(Path(args.signer).read_bytes()).hexdigest()
    encoded = json.dumps(report, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")
