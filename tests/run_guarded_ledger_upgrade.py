#!/usr/bin/env python3
"""Move live standalone purchases across two signed updates while the native stock stays fenced."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import tempfile
import threading

from local_client import Api, Project
from lost_response import drop_committed_response
from php_catalog_fixture import install_laravel
from release_recovery import receipt, sign
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_inventory_handoff import exporter, json_request
from run_inventory_ledger_migration import OPENING, check_ledger, migrate, previous_exporter, read_manifest, sha
from run_laravel_inventory import SPEC, WORKFLOW, denied, execute, init
from run_php_fpm_catalog import fpm_catalog_app
from run_queue_recovery import local_docker
from run_signed_ledger_upgrade import sale, replay_sales
from run_standalone_catalog import private_json
from run_standalone_flask import clean_env, inspect_bundle
from run_standalone_php_catalog import publish_example


# Digest of the actual two SDK trees in the source release that introduced live-ledger migration.
BASELINE_SDK = "41c6a292669c88686b9d9a6c4c0e77a07f31b413c7e36f57444ebb67ca6ae884"


def capture(base, project_id, editor, keys, out, *options, script=None, refused=False):
    command = exporter(base, project_id, keys, out, *options)
    if script:
        command[2] = script
    result = subprocess.run(command, env={**clean_env(), "NEXUS_PROJECT_KEY": editor.token},
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=40)
    if refused:
        verify(result.returncode != 0 and not out.exists(), "An unlinked or stale export was published")
        return None
    verify(result.returncode == 0 and out.is_dir(), f"Export {out.name} exited {result.returncode}")
    return json.loads((out / "handoff.json").read_bytes())


def binding(fence):
    return {k: fence[k] for k in ("generation", "fence_id")}


def resume(fence):
    return ["--fence-generation", str(fence["generation"]), "--fence-id", fence["fence_id"]]


def key_pair(signer, directory, name):
    private, public = directory / (name + ".key"), directory / (name + ".pub")
    subprocess.run([signer, "keygen", "-private", private, "-public", public],
                   check=True, timeout=15, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    return private, public


def added_private(spec, name):
    changed = deepcopy(spec)
    books = next(resource for resource in changed["resources"] if resource["name"] == "books")
    books["fields"].append({"name": name, "type": "text", "private": True})
    return changed


def linked(editor, project, previous, envelope, expected_version):
    fencepath = project.path + "/write-fence"
    old = json.loads((previous / "handoff.json").read_bytes())
    active = editor.call("GET", fencepath)
    current = editor.call("GET", project.path + "/schema")
    verify(active["active"] and active["generation"] == old["generation"] + 1 and active["fence_id"] != old["fence_id"]
           and expected_version == current["version"] == active["definition_version"] == old["definition_version"] + 1
           and current["digest"] == active["definition_digest"], "Signed change failed to rotate and retain the write fence")
    link = editor.call("GET", fencepath + "/continuity")
    expected = {"project_id": old["project_id"], "release_sha256": envelope["sha256"]}
    for field in ("generation", "fence_id", "definition_version", "definition_digest"):
        expected[field] = active[field]
        expected["previous_" + field] = old[field]
    verify(link == expected, "Native continuity receipt did not bind both acquisitions and the signed release")
    recorded = editor.call("GET", project.path + "/releases/" + envelope["sha256"])
    verify(recorded == {"sha256": envelope["sha256"], "version": expected_version}, "Wrong committed release receipt")
    return current, active, link


def install_through_lost_response(source, peer, project, token, item, envelope):
    """The replica submits fresh independent purchase attempts until a postcommit refusal is observed."""
    ready, committed, afterward, stop = (threading.Event() for _ in range(4))
    route = project.path + "/operations/" + WORKFLOW

    def purchases():
        count = 0
        with closing(Api(peer, token)) as client:
            while not stop.is_set():
                postcommit = committed.is_set()
                status, raw = client.raw("POST", route, {"book": item, "qty": 1},
                                         {"Idempotency-Key": "native-during-release-" + str(count)})
                denied((status, json.loads(raw)), 409, "project_write_fenced")
                count += 1
                ready.set()
                if postcommit:
                    afterward.set()
                stop.wait(.005)
        return count

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(purchases)
        try:
            verify(ready.wait(4), "No native buyer before the signed request")
            response = drop_committed_response(source.base, project.deploy.token, project.path + "/releases", envelope)
            verify(response.get("version") == 2, "Forwarder did not observe a committed release")
            source.process.kill()
            verify(source.process.wait(timeout=5) == -signal.SIGKILL, "Original API did not terminate")
            committed.set()
            verify(afterward.wait(4), "No postcommit native buyer on the surviving replica")
        finally:
            stop.set()
            count = future.result(timeout=12)
    return count


def run(args, work):
    private, public = key_pair(args.signer, work, "release")
    foreign, _ = key_pair(args.signer, work, "untrusted")
    predecessor = previous_exporter(args.previous_source, work, expected_digest=BASELINE_SDK)
    apps = [work / ("release-" + str(n)) for n in (1, 2, 3)]
    state = work / "state"
    state.mkdir(mode=0o700)
    live, backups = state / "orders.sqlite", [state / "before-2.sqlite", state / "before-3.sqlite"]
    grants = {alias: {"scope": scope, "token": secrets.token_urlsafe(32)}
              for alias, scope in (("alice", "east"), ("bob", "west"))}
    grants_file = state / "grants.json"
    private_json(grants_file, grants)
    with private_database_core(args.core, release_public_key=public) as source, ExitStack() as clients:
        project = Project(source.base, source.admin, "guarded-bookstore")
        clients.callback(project.editor.close)
        clients.callback(project.deploy.close)
        project_id = project.path.rsplit("/", 1)[1]
        route = project.path + "/operations/" + WORKFLOW
        release_path, fence_path = project.path + "/releases", project.path + "/write-fence"
        project.provision(json.loads(SPEC.read_bytes()))
        items = {scope: project.editor.call("POST", project.data("books"),
                                           {"shop": scope, "title": "Book", "available": units})["id"]
                 for scope, units in OPENING.items()}
        first = project.editor.call("POST", project.path + "/freeze", {})
        readers = {scope: clients.enter_context(closing(project.issue("role:" + scope))) for scope in OPENING}
        buyer = clients.enter_context(closing(project.issue("operation:" + WORKFLOW)))
        keys = work / "native-grants.json"
        private_json(keys, {s: x.token for s, x in readers.items()})
        excluded = [source.admin, project.deploy.token, project.editor.token, buyer.token, *[x.token for x in readers.values()]]
        # Cancel an unused rehearsal before any standalone sales, then take the actual opening snapshot.
        obsolete = work / "unused-acquisition"
        old = capture(source.base, project_id, project.editor, keys, obsolete, "--acquire-fence", script=predecessor)
        project.editor.call("PUT", fence_path, {"active": False, "expected_generation": old["generation"],
                            "fence_id": old["fence_id"], "definition_version": first["version"], "definition_digest": first["digest"]})
        a = capture(source.base, project_id, project.editor, keys, apps[0], "--acquire-fence", script=predecessor)
        verify(a["format"] == "nexuscore.inventory-handoff.v1" and a["fence_id"] != old["fence_id"], "Missing predecessor acquisition")
        denied(json_request(project.editor, "GET", fence_path + "/continuity"), 404, "fence_continuity_not_found")
        capture(source.base, project_id, project.editor, keys, work / "unlinked", *resume(a),
                "--previous-handoff", obsolete / "handoff.json", refused=True)
        hashes = [inspect_bundle(apps[0], excluded, entrypoint="public/index.php")]
        if args.previous_example_out:
            shutil.copytree(apps[0], work / "pristine-before")
        framework = install_laravel(args.php, args.composer, apps[0], work / "composer", inventory=True)
        init(args.php, apps[0], live)
        identity = live.stat().st_ino
        with fpm_catalog_app(args.fpm, args.nginx, apps[0], grants_file, work / "fpm-before", inventory_db=live) as gateway:
            sales = [sale(gateway, route, grants, items, "alice", 3, "first", 1),
                     sale(gateway, route, grants, items, "bob", 4, "first", 1)]
        opening_sales = list(sales)
        prior = check_ledger(live, a["dataset_id"], 0, items, sales)

        def signed(name, previous, spec, fence, key=private):
            return sign(args.signer, key, work, name, project_id, previous, spec,
                        write_fence=binding(fence) if fence else None)

        target = added_private(first["spec"], "subtitle")
        valid = signed("private-subtitle", first, target, a)
        denied(json_request(project.editor, "POST", release_path, valid), 403, "forbidden")
        denied(json_request(project.deploy, "POST", release_path, signed("foreign", first, target, a, foreign)), 403, "invalid_release")
        denied(json_request(project.deploy, "POST", release_path, signed("ordinary", first, target, None)), 409, "project_write_fenced")
        denied(json_request(project.deploy, "POST", release_path, signed("obsolete", first, target, old)), 409, "fence_conflict")
        claim = deepcopy(target)
        claim["policies"]["east"]["books"]["match"]["shop"] = "west"
        public_field = deepcopy(target)
        next(r for r in public_field["resources"] if r["name"] == "books")["fields"][-1].pop("private")
        role = deepcopy(target)
        role["policies"]["another"] = deepcopy(role["policies"]["east"])
        for name, spec in (("seller-ownership", claim), ("public-field", public_field), ("role", role)):
            env = signed(name, first, spec, a)
            denied(json_request(project.deploy, "POST", release_path, env), 409, "fenced_release_incompatible")
            denied(json_request(project.editor, "GET", release_path + "/" + env["sha256"]), 404, "release_receipt_not_found")
        verify(project.editor.call("GET", project.path + "/schema") == first, "Rejected update changed the definition")
        denied(json_request(project.editor, "GET", fence_path + "/continuity"), 404, "fence_continuity_not_found")

        peer, _ = source.start_replica()
        native_denials = install_through_lost_response(source, peer, project, buyer.token, items["east"], valid)
        restarted, _ = source.start_replica()
        editor = clients.enter_context(closing(Api(restarted, project.editor.token)))
        deploy = clients.enter_context(closing(Api(restarted, project.deploy.token)))
        receipt(json_request(deploy, "POST", release_path, valid), 2, "lost guarded release reply")
        second, fence2, link2 = linked(editor, project, apps[0], valid, 2)
        denied(json_request(deploy, "GET", fence_path + "/continuity"), 403, "forbidden")
        with closing(Api(restarted, readers["east"].token)) as scoped:
            denied(json_request(scoped, "GET", fence_path + "/continuity"), 403, "forbidden")
        capture(restarted, project_id, editor, keys, work / "stale-resume", *resume(a), refused=True)
        capture(restarted, project_id, editor, keys, work / "wrong-source", *resume(fence2),
                "--previous-handoff", obsolete / "handoff.json", refused=True)
        b = capture(restarted, project_id, editor, keys, apps[1], *resume(fence2), "--previous-handoff", apps[0] / "handoff.json")
        verify(b["format"] == "nexuscore.inventory-handoff.v2" and b["continuity"] == link2, "Wrong native proof in v2 export")
        hashes.append(inspect_bundle(apps[1], excluded, entrypoint="public/index.php"))
        if args.example_out:
            shutil.copytree(apps[1], work / "pristine-after")

        third_env = signed("private-edition", second, added_private(second["spec"], "edition_note"), b)
        applied = deploy.call("POST", release_path, third_env)
        verify(applied.get("version") == 3, "Second signed release did not advance")
        _, fence3, link3 = linked(editor, project, apps[1], third_env, 3)
        receipt(json_request(deploy, "POST", release_path, valid), 2, "old guarded release after second successor")
        verify(editor.call("GET", fence_path) == fence3, "An older replay rewound the native hold")
        c = capture(restarted, project_id, editor, keys, apps[2], *resume(fence3), "--previous-handoff", apps[1] / "handoff.json")
        hashes.append(inspect_bundle(apps[2], excluded, entrypoint="public/index.php"))
        verify(c["continuity"] == link3 and len({x["dataset_id"] for x in (a,b,c)}) == 3, "Broken second guarded link")
        capture(restarted, project_id, editor, keys, work / "skipped", *resume(fence3),
                "--previous-handoff", apps[0] / "handoff.json", refused=True)
        denied(execute(restarted, route, buyer.token, items["west"], 1, "native-check-after"), 409, "project_write_fenced")
        verify(editor.call("GET", project.data("reservations")) == [], "Native checkout accepted a reservation under hold")
        for s, reader in readers.items():
            with closing(Api(restarted, reader.token)) as scoped:
                verify(scoped.call("GET", project.data("books")) == [{"id": items[s], "available": OPENING[s]}],
                       "Native source balance, owner or projected fields changed")
    remaining = subprocess.check_output([*local_docker(), "ps", "-a", "-q", "--filter", "id=" + source.container], timeout=15)
    verify(not remaining.strip(), "Private PostgreSQL still present before detached migrations")

    skipped = state / "unused.sqlite"
    digest = sha(live)
    verify(migrate(apps[2], apps[0], live, skipped, expected="refused") == {"error": "invalid_release"}
           and not skipped.exists() and sha(live) == digest, "Skipped offline successor altered live state")
    receipts = []
    for index, (old_app, new_app, backup) in enumerate(zip(apps, apps[1:], backups), start=1):
        baseline = list(sales)
        plan = migrate(new_app, old_app, live, backup, plan=True, expected="planned")
        verify(not backup.exists() and plan["reservations"] == len(baseline), "Plan changed state or reported wrong inventory")
        change = migrate(new_app, old_app, live, backup, expected="migrated")
        old_layout = 0 if index == 1 else 2
        old_stock = check_ledger(backup, read_manifest(old_app)["dataset_id"], old_layout, items, baseline)
        verify(sha(backup) == change["backup_sha256"] and check_ledger(live, read_manifest(new_app)["dataset_id"], 2, items, baseline)
               == old_stock and live.stat().st_ino == identity, "Committed upgrade changed a balance or receipt")
        verify(install_laravel(args.php, args.composer, new_app, work / "composer", inventory=True) == framework,
               "Locked Laravel version changed")
        with fpm_catalog_app(args.fpm, args.nginx, new_app, grants_file, work / f"fpm-{index}", inventory_db=live) as gateway:
            replay_sales(gateway, route, grants, items, sales, index + 1)
            sales.append(sale(gateway, route, grants, items, "alice" if index == 1 else "bob", index + 1, "after-update", index + 1))
        retry = migrate(new_app, old_app, live, backup, expected="already_applied")
        verify(retry["backup_sha256"] == sha(backup) and retry["reservations"] == len(sales), "Operator retry lost new sales")
        receipts.append({"plan": plan, "applied": change, "operator_retry": retry["status"], "backup_sales":len(baseline)})
    balances = check_ledger(live, c["dataset_id"], 2, items, sales)
    verify(check_ledger(backups[0], a["dataset_id"], 0, items, opening_sales) == prior, "Later changes altered first backup")
    report = {"status":"passed", "previous_sdk_sha256":BASELINE_SDK, "framework":framework,
              "source_database_removed_before_migrations":True, "capture_receipts":[a,b,c], "generated_files_sha256":hashes,
              "native_fresh_purchases_refused_during_rollout":native_denials, "native_final_stock":OPENING,
              "original_api_killed_after_lost_signed_release_reply":True, "release_replay_on_replacement":True,
              "rejected_incompatible_updates":["seller-ownership","public-field","role"],
              "ordinary_signed_update_blocked":True, "wrong_signer_blocked":True, "editor_deploy_blocked":True,
              "unrelated_acquisition_rejected":True, "unlinked_native_receipt_http":404, "stale_capture_rejected":True,
              "skipped_online_and_offline_successor_rejected":True, "private_balance_before":prior, "final_balance":balances,
              "durable_reservations_and_exact_receipts":len(sales), "same_live_inode":True, "upgrades":receipts}
    for dest, name in ((args.previous_example_out, "pristine-before"), (args.example_out, "pristine-after")):
        if dest:
            publish_example(work / name, dest)
    return source.serialize_report(report)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "signer", "php", "composer", "nginx", "fpm"):
        cli.add_argument("--" + name, type=executable, required=True)
    cli.add_argument("--previous-source", type=Path, required=True, help="85ed3e9 source ZIP or its extracted root")
    cli.add_argument("--previous-example-out", type=Path)
    cli.add_argument("--example-out", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    destinations = [p for p in (args.previous_example_out, args.example_out) if p]
    verify(len(set(p.resolve() for p in destinations)) == len(destinations) and not any(os.path.lexists(p) for p in destinations),
           "Use distinct, fresh example destinations")
    verify(os.environ.get("COMPOSER_DISABLE_NETWORK") == "1" and os.environ.get("COMPOSER_CACHE_DIR"),
           "Use a populated offline Composer cache")
    signal.signal(signal.SIGTERM, interrupt)
    started = datetime.now(timezone.utc).isoformat()
    with tempfile.TemporaryDirectory(prefix="nx-guarded-ledger-") as tmp:
        payload = json.loads(run(args, Path(tmp)))
    payload.update(started_utc=started, completed_utc=datetime.now(timezone.utc).isoformat(),
                   binary_sha256={k:sha(Path(getattr(args,k))) for k in ("core","signer")})
    output = json.dumps(payload, indent=2) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    print(output, end="")


if __name__ == "__main__":
    main()
