#!/usr/bin/env python3
"""Exercise a manually drained Laravel inventory handoff across signed native definition changes."""

import argparse
from contextlib import ExitStack, closing
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
from tempfile import TemporaryDirectory

from local_client import Api, Project
from php_catalog_fixture import install_laravel
from release_recovery import receipt, release, sign
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_inventory_ledger_migration import OPENING, check_ledger, migrate, read_manifest, sha
from run_laravel_inventory import SPEC, WORKFLOW, completed, denied, execute, export, init
from run_php_fpm_catalog import fpm_catalog_app
from run_standalone_catalog import private_json


def signed_change(args, work, project, state, spec, name):
    plan = project.editor.call("POST", project.path + "/schema/plan", {"base_version": state["version"], "spec": spec})
    verify(plan["requires_signed_release"] and plan["digest"] != state["digest"] and plan["changes"],
           "The frozen project did not plan an effective signed change")
    project_id = project.path.rsplit("/", 1)[1]
    envelope = sign(args.signer, work / "release.key", work, name, project_id, state, spec)
    status, applied = release(project.base, project, envelope)
    version = state["version"] + 1
    verify(status == 200 and applied.get("version") == version and applied.get("digest") == plan["digest"],
           "Signed release did not install the planned definition")
    receipt(release(project.base, project, envelope), version, name)
    current = project.editor.call("GET", project.path + "/schema")
    verify(current["mode"] == "production" and current["version"] == version and current["digest"] == plan["digest"],
           "Native definition after signing differs from the plan")
    return current, sha(work / (name + ".signed.json"))


def capture(project, keys, work, ids, state, readers):
    version = state["version"]
    bundle = work / ("native-v" + str(version))
    project_id = project.path.rsplit("/", 1)[1]
    verify(project.editor.call("GET", project.path + "/write-fence")["active"] is False, "Expected manual capture")
    verify(project.editor.call("GET", project.data("reservations")) == [], "Native source acquired a reservation")
    for scope, reader in readers.items():
        verify(reader.call("GET", project.data("books")) == [{"id": ids[scope], "available": OPENING[scope]}],
               "Source seller visibility or opening balance changed")
    export(project.base, project_id, project.editor.token, keys, bundle)
    manifest = read_manifest(bundle)
    verify(manifest["project_id"] == project_id and manifest["definition_version"] == version
           and manifest["definition_digest"] == state["digest"] and manifest["seed_sha256"] == sha(bundle / "seed.sqlite")
           and manifest["scopes"] == sorted(ids) and not (bundle / "handoff.json").exists(),
           "Export did not capture the selected native frozen revision and seller scopes")
    check_ledger(bundle / "seed.sqlite", manifest["dataset_id"], 0, ids, [])
    return bundle, manifest


def sale(gateway, route, grants, ids, alias, quantity, key, version):
    grant = grants[alias]
    item = ids[grant["scope"]]
    with closing(Api(gateway.base, grant["token"])) as client:
        status, raw, headers = client.raw_with_headers("POST", route, {"book": item, "qty": quantity},
                                                      {"Idempotency-Key": key})
    ident = completed((status, json.loads(raw)), item)
    verify(headers.get("Nexus-Definition-Version") == str(version), "Generated HTTP service served the wrong revision")
    return {"id": ident, "item": item, "scope": grant["scope"], "principal": alias, "quantity": quantity, "key": key}


def replay_sales(gateway, route, grants, ids, sales, version):
    for row in sales:
        verify(sale(gateway, route, grants, ids, row["principal"], row["quantity"], row["key"], version) == row,
               "An authenticated checkout changed after the signed update")


def exercise(args, work, source):
    with ExitStack() as clients:
        project = Project(source.base, source.admin, "signed-bookshop")
        for connection in (project.editor, project.deploy):
            clients.callback(connection.close)
        project.provision(json.loads(SPEC.read_bytes()))
        ids = {scope: project.editor.call("POST", project.data("books"),
                                          {"shop": scope, "title": "Book", "available": count})["id"]
               for scope, count in OPENING.items()}
        v1 = project.editor.call("POST", project.path + "/freeze", {})
        verify(v1["version"] == 1 and v1["mode"] == "production", "Expected a frozen v1")
        # This private source has no application writers. Only read-only seller keys are issued after seeding.
        readers = {scope: clients.enter_context(closing(project.issue("role:" + scope))) for scope in OPENING}
        keys = work / "source-readers.json"
        private_json(keys, {scope: reader.token for scope, reader in readers.items()})
        route = project.path + "/operations/" + WORKFLOW
        for scope in OPENING:
            denied(execute(project.base, route, readers[scope].token, ids[scope], 1, "check-writer"), 403, "forbidden")
        first, m1 = capture(project, keys, work, ids, v1, readers)
        framework = install_laravel(args.php, args.composer, first, work / "composer", inventory=True)
        verify(framework["composer_network_disabled"], "An offline locked Laravel installation is required")
        private = work / "state"
        private.mkdir(mode=0o700)
        live, backup = private / "selling.sqlite", private / "prior.sqlite"
        unused = private / "declined.sqlite"
        grants = {alias: {"scope": scope, "token": secrets.token_urlsafe(32)}
                  for alias, scope in (("alice", "east"), ("bob", "west"))}
        grants_file = private / "grants.json"
        private_json(grants_file, grants)
        init(args.php, first, live)
        with fpm_catalog_app(args.fpm, args.nginx, first, grants_file, work / "gateway-1", inventory_db=live) as http:
            sales = [sale(http, route, grants, ids, "alice", 3, "order-1", 1),
                     sale(http, route, grants, ids, "bob", 4, "order-1", 1)]
        opening_sales = list(sales)
        before = check_ledger(live, m1["dataset_id"], 0, ids, sales)
        metadata = deepcopy(v1["spec"])
        books = next(resource for resource in metadata["resources"] if resource["name"] == "books")
        books["fields"].append({"name": "subtitle", "type": "text"})
        v2, sig2 = signed_change(args, work, project, v1, metadata, "optional-book-subtitle")
        second, m2 = capture(project, keys, work, ids, v2, readers)
        verify(m2["dataset_id"] != m1["dataset_id"], "Expected a fresh export")
        verify(install_laravel(args.php, args.composer, second, work / "composer", inventory=True) == framework,
               "The generated application did not install the same offline Laravel runtime")
        prior = sha(live)
        default_refusals = {}
        for name, dry_run in (("plan", True), ("apply", False)):
            refusal = migrate(second, first, live, backup, plan=dry_run, expected="refused")
            verify(refusal == {"error": "manual_source_approval_required"} and not backup.exists() and sha(live) == prior,
                   "Manual capture acceptance was implicit or an unapproved migration changed state")
            default_refusals[name] = refusal
        plan = migrate(second, first, live, backup, plan=True, allow_manual_source=True, expected="planned")
        verify(not backup.exists() and sha(live) == prior, "Planning modified the ledger or published a backup")
        migrated = migrate(second, first, live, backup, allow_manual_source=True, expected="migrated")
        retained = sha(backup)
        verify(retained == migrated["backup_sha256"] and check_ledger(backup, m1["dataset_id"], 0, ids, sales) == before
               and check_ledger(live, m2["dataset_id"], 2, ids, sales) == before,
               "Published rollback copy or migrated ledger differs from original sales")
        with fpm_catalog_app(args.fpm, args.nginx, second, grants_file, work / "gateway-2", inventory_db=live) as http:
            replay_sales(http, route, grants, ids, sales, 2)
            sales.append(sale(http, route, grants, ids, "bob", 5, "order-2", 2))
            renamed = deepcopy(v2["spec"])
            workflow = renamed["workflows"][WORKFLOW]
            workflow["inputs"]["copies"] = workflow["inputs"].pop("qty")
            workflow["steps"][0]["take"]["available"] = "$in.copies"
            workflow["steps"][1]["set"]["quantity"] = "$in.copies"
            v3, sig3 = signed_change(args, work, project, v2, renamed, "rename-quantity")
            third, m3 = capture(project, keys, work, ids, v3, readers)
            verify(m2["quantity_input"] == "qty" and m3["quantity_input"] == "copies"
                   and len({m["dataset_id"] for m in (m1, m2, m3)}) == 3, "Missing incompatible but valid successor")
            prior = sha(live)
            refusals = {}
            for name, target, dry_run in (("contract_plan", third, True), ("contract_apply", third, False),
                                          ("downgrade_apply", first, False)):
                refusals[name] = migrate(target, second, live, unused, plan=dry_run, allow_manual_source=True, expected="refused")
                verify(refusals[name] == {"error": "invalid_release"} and not unused.exists()
                       and sha(live) == prior and sha(backup) == retained, "Refusal modified the ledger or rollback copy")
            replay_sales(http, route, grants, ids, sales, 2)
        balances = check_ledger(live, m2["dataset_id"], 2, ids, sales)
        check_ledger(backup, m1["dataset_id"], 0, ids, opening_sales)
        return {"result": "passed", "capture": "manual; all native application writers drained on a private fixture",
                "framework": framework, "definition_digests": [m["definition_digest"] for m in (m1, m2, m3)],
                "signed_envelope_file_sha256": {"v2": sig2, "v3": sig3}, "signed_native_replays": 2,
                "opening_units": OPENING, "before_upgrade_units": before, "final_units": balances,
                "purchase_response_versions": [1, 1, 2], "v2_replays_before_refusal": 2, "v2_replays_after_refusal": 3,
                "backed_up_receipts": len(opening_sales), "final_live_receipts": len(sales),
                "manual_source_without_approval": default_refusals, "plan": plan, "migration": migrated,
                "refusals": refusals, "backup_unchanged_after_refusals": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for tool in ("core", "signer", "php", "composer", "nginx", "fpm"):
        parser.add_argument("--" + tool, type=executable, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    verify(os.environ.get("COMPOSER_DISABLE_NETWORK") == "1", "Set COMPOSER_DISABLE_NETWORK=1 and supply a warm cache")
    signal.signal(signal.SIGTERM, interrupt)
    started = datetime.now(timezone.utc).isoformat()
    with TemporaryDirectory(prefix="nexus-signed-ledger-", dir="/tmp") as tmp:
        work = Path(tmp)
        public = work / "release.pub"
        subprocess.run([args.signer, "keygen", "-private", work / "release.key", "-public", public],
                       check=True, timeout=15, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        with private_database_core(args.core, release_public_key=public) as source:
            report = exercise(args, work, source)
            report.update(started_utc=started, completed_utc=datetime.now(timezone.utc).isoformat(),
                          binary_sha256={n: sha(Path(getattr(args, n))) for n in ("core", "signer")})
            output = source.serialize_report(report)
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    print(output, end="")


if __name__ == "__main__":
    main()
