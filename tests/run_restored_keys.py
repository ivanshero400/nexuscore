#!/usr/bin/env python3
"""Verify logical recovery of current and historical project credentials using ordinary private HTTP requests."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import stat
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier

from recovery import ROOT, cmd
from recovery_trust import require
from run_queue_recovery import executable, interrupt, local_docker
from run_restored_sessions import run_private_restore


DEFINITION = {
    "resources": [{"name": "books", "fields": [
        {"name": "title", "type": "text"}, {"name": "published", "type": "boolean"},
        {"name": "private_note", "type": "text", "private": True},
    ]}],
    "policies": {"catalog": {"books": {"methods": ["GET"], "fields": ["title"], "match": {"published": True}}}},
}


@dataclass
class Key:
    id: str
    role: str
    secret: str = field(repr=False)


@dataclass
class Shop:
    id: str
    name: str
    keys: dict
    schema: dict
    creation_nonce: str = field(repr=False)

    @property
    def path(self):
        return "/v1/projects/" + self.id

    @staticmethod
    def create_request(api, admin, name, nonce):
        status, body = api.raw("POST", "/v1/projects", admin, json.dumps({"name": name}).encode(),
                               headers={"Idempotency-Key": nonce})
        require(status == 200, "Idempotent allocation did not succeed")
        return json.loads(body)

    def replay_credentials(self, api, admin, available):
        result = self.create_request(api, admin, self.name, self.creation_nonce)
        expected = {"id": self.id, "name": self.name}
        if available:
            expected.update(key=self.keys["editor"].secret, deploy_key=self.keys["deploy"].secret)
        else:
            expected["credentials_available"] = False
        require(result == expected, "Creation replay returned unexpected bootstrap authority")

    @classmethod
    def create(cls, api, admin, name):
        nonce = secrets.token_hex(16)
        project = cls.create_request(api, admin, name, nonce)
        shop = cls(project["id"], name, {}, {}, nonce)
        editor = project["key"]
        inventory = api.call("GET", shop.path + "/keys", editor)
        require(len(inventory) == 2 and {k["role"] for k in inventory} == {"editor", "deploy"},
                "Expected two distinct bootstrap roles")
        for k in inventory:
            role = k["role"]
            shop.keys[role] = Key(k["id"], role, editor if role == "editor" else project["deploy_key"])
        api.call("POST", shop.path + "/schema", editor, {"base_version": 0, "spec": DEFINITION})
        api.call("POST", shop.path + "/freeze", editor, {})
        shop.schema = api.call("GET", shop.path + "/schema", editor)
        require(shop.schema["mode"] == "production", "Expected a frozen project")
        for title, published in (("listed", True), ("draft", False)):
            api.call("POST", shop.path + "/data/books", editor,
                     {"title": name + "-" + title, "published": published, "private_note": name})
        return shop

    def issue(self, api, label, role):
        key = api.call("POST", self.path + "/keys", self.keys["editor"].secret, {"role": role})
        self.keys[label] = Key(key["id"], role, key["key"])

    def check(self, api, key, allowed):
        status = 200 if allowed else 403
        if key.role == "editor":
            result = api.call("GET", self.path + "/keys", key.secret, expected=status)
            if allowed:
                require(any(k["id"] == key.id and k["role"] == "editor" for k in result), "Missing editor membership")
        elif key.role == "deploy":
            result = api.call("GET", self.path + "/openapi", key.secret, expected=status)
            if allowed:
                require("/releases/{sha256}" in result["paths"], "Deployment credential cannot inspect release receipts")
                api.call("GET", self.path + "/keys", key.secret, expected=403)
        else:
            rows = api.call("GET", self.path + "/data/books", key.secret, expected=status)
            if allowed:
                titles = sorted(row["title"] for row in rows)
                if key.role == "role:catalog":
                    require(titles == [self.name + "-listed"] and set(rows[0]) == {"id", "title"},
                            "Named policy did not enforce the published row and field projection")
                else:
                    require(key.role == "reader" and titles == [self.name + "-draft", self.name + "-listed"]
                            and all("private_note" not in row for row in rows), "Reader view differs from its policy")
                api.call("GET", self.path + "/keys", key.secret, expected=403)
        return status

    def catalog(self, api, editor):
        return {k["id"]: k["role"] for k in api.call("GET", self.path + "/keys", editor.secret)}


def observed(shop, api, active_labels):
    return {label: shop.check(api, key, label in active_labels) for label, key in shop.keys.items()}


def approved_entries(shop, current, labels):
    entries = []
    for label in labels:
        key = shop.keys[label]
        require(current.get(key.id) == key.role, "Outside authority does not approve this project credential")
        entries.append({"project_id": shop.id, "id": key.id, "role": current[key.id]})
    return entries


def offline_command(api, shop, ops, destination):
    env = {**os.environ, "NEXUS_RESTORE_CONTROL_DB": api.control_db, "NEXUS_RECOVERY_DB_USER": "postgres"}
    result = subprocess.run([ops / "recover-editor.sh", api.recovery_project, shop.id, destination],
                            env=env, capture_output=True, timeout=45)
    return result.returncode, result.stdout + result.stderr


def check_private_recovery(api, shop, ops, folder):
    docker = local_docker()
    second_network = "nexus-key-privacy-" + secrets.token_hex(12)
    with ExitStack() as cleanup:
        cmd([*docker, "network", "create", "--internal", second_network])
        cleanup.callback(cmd, [*docker, "network", "rm", second_network])
        internal = cmd([*docker, "network", "inspect", "--format", "{{.Internal}}", second_network])
        require(internal.stdout.strip() == b"true", "Expected a disposable internal network")
        cmd([*docker, "network", "connect", second_network, api.container])
        cleanup.callback(cmd, [*docker, "network", "disconnect", second_network, api.container])
        destination = folder / "unissued-editor.json"
        code, _ = offline_command(api, shop, ops, destination)
        require(code != 0 and not destination.exists(), "Dual-homed API allowed delivery of a recovery credential")
        observed = cmd([*docker, "exec", "--user", "postgres", "-e", "PGDATABASE=" + api.control_db,
                        api.recovery_project + "-db-1", "psql", "-XqAtw", "-U", "postgres",
                        "-c", "SELECT count(*) FROM nexus_control.keys"])
        require(observed.stdout.strip() == b"0", "Isolation check allowed a key to enter the restored catalog")


def fresh_editor(api, shop, ops, folder, *, compete):
    run = partial(offline_command, api, shop, ops)
    sentinel = folder / (shop.id + "-existing")
    sentinel.write_bytes(b"existing")
    sentinel.chmod(0o600)
    require(run(sentinel)[0] != 0 and sentinel.read_bytes() == b"existing",
            "Offline editor tool accepted or replaced an existing unrelated file")

    destination = folder / (shop.id + ".json")
    paths = [destination]
    if compete:
        paths.append(folder / (shop.id + "-competing.json"))
        start = Barrier(2)

        def claim(path):
            start.wait(timeout=10)
            return run(path)

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = list(pool.map(claim, paths))
    else:
        attempts = [run(destination)]
    winners = [path for path, (code, _) in zip(paths, attempts) if code == 0]
    require(len(winners) == 1, "Expected exactly one successful offline editor issuance")
    destination = winners[0]
    first = destination.read_bytes()
    credentials = json.loads(first)
    key = Key(credentials["id"], credentials["role"], credentials["key"])
    require(credentials["project_id"] == shop.id and key.role == "editor" and
            stat.S_IMODE(destination.stat().st_mode) == 0o600, "Unexpected recovery credential delivery")
    messages = b"".join(message for _, message in attempts)
    code, retry_message = run(destination)
    require(code == 0 and destination.read_bytes() == first, "Retry failed to verify the original editor credential")
    code, extra_message = run(folder / (shop.id + "-extra.json"))
    require(code != 0, "A second editor was minted in an already managed project")
    require(key.secret.encode() not in messages + retry_message + extra_message, "Recovery command exposed its credential")
    for path in paths:
        if path != destination and path.exists():
            # A competing process may already have durably prepared its file before the other commit won.
            unused = json.loads(path.read_bytes())
            require(unused["key"].encode() not in messages, "Competing issuance exposed its candidate credential")
            shop.check(api, Key(unused["id"], unused["role"], unused["key"]), False)
    return key, destination


def retire_recovered_editor(recovered, source, shop, neighbor, editors, receipt, ops):
    retired = editors[shop.id]
    response = recovered.call("POST", shop.path + "/keys", retired.secret, {"role": "editor"})
    replacement = Key(response["id"], response["role"], response["key"])
    recovered.call("DELETE", shop.path + "/keys/" + retired.id, replacement.secret)
    shop.check(recovered, retired, False)
    contents = receipt.read_bytes()
    code, messages = offline_command(recovered, shop, ops, receipt)
    require(code != 0 and receipt.read_bytes() == contents and retired.secret.encode() not in messages,
            "A retired recovery receipt was acknowledged, replaced or disclosed")
    shop.check(recovered, retired, False)
    require(shop.catalog(recovered, replacement) == {replacement.id: "editor"}, "Replacement failed to retain sole authority")
    neighbor.check(recovered, replacement, False)
    shop.check(source, replacement, False)
    neighbor_editor = editors[neighbor.id]
    require(neighbor.catalog(recovered, neighbor_editor) == {neighbor_editor.id: "editor"},
            "Replacing this project's editor changed its neighbor's inventory")


def scenario(source, admin, backup, restore, *, mode, ops):
    shop = Shop.create(source, admin, "main-books")
    neighbor = Shop.create(source, admin, "neighbor-books")
    for label, role in (("old_editor", "editor"), ("old_reader", "reader"),
                        ("reader", "reader"), ("catalog", "role:catalog")):
        shop.issue(source, label, role)
    neighbor.issue(source, "reader", "reader")
    tenants = (shop, neighbor)
    snapshot = {t.id: set(t.keys) for t in tenants}
    for t in tenants:
        observed(t, source, snapshot[t.id])
    source.call("PATCH", neighbor.path, admin, {"status": "archived"})
    backup()
    source.call("PATCH", neighbor.path, admin, {"status": "active"})

    for label in ("old_editor", "old_reader"):
        source.call("DELETE", shop.path + "/keys/" + shop.keys[label].id, shop.keys["editor"].secret)
    rotated = source.call("POST", shop.path + "/deployment-key", admin)
    shop.keys["new_deploy"] = Key(rotated["id"], "deploy", rotated["deploy_key"])
    shop.issue(source, "new_reader", "reader")
    source_labels = {shop.id: {"editor", "catalog", "reader", "new_deploy", "new_reader"},
                     neighbor.id: snapshot[neighbor.id]}
    current = {t.id: t.catalog(source, t.keys["editor"]) for t in tenants}
    before = {t.name: observed(t, source, source_labels[t.id]) for t in tenants}
    shop.replay_credentials(source, admin, False)

    # Deliberately omit the shop's still-current broad reader. Post-snapshot keys must be issued afresh.
    selected = {shop.id: {"catalog", "editor"}, neighbor.id: {"editor", "deploy", "reader"}}
    if mode == "inventory":
        inventory = [entry for t in tenants for entry in approved_entries(t, current[t.id], sorted(selected[t.id]))]
        recovered = restore(inventory=inventory)
    else:
        recovered = restore()
    statuses = {p["id"]: p["status"] for p in recovered.call("GET", "/v1/projects", admin)}
    require(statuses == {shop.id: "active", neighbor.id: "archived"}, "Project statuses differ from the snapshot")
    # An archived tenant remains unavailable even when its current credential was explicitly retained.
    neighbor.check(recovered, neighbor.keys["reader"], False)
    shop.replay_credentials(recovered, admin, mode == "baseline")
    with TemporaryDirectory() as private_dir:
        if mode == "default":
            check_private_recovery(recovered, shop, ops, Path(private_dir))
            initial, receipt = fresh_editor(recovered, shop, ops, Path(private_dir), compete=True)
            neighbor_editor, _ = fresh_editor(recovered, neighbor, ops, Path(private_dir), compete=False)
            editors = {shop.id: initial, neighbor.id: neighbor_editor}
        else:
            editors = {t.id: t.keys["editor"] for t in tenants}
        recovered.call("PATCH", neighbor.path, admin, {"status": "active"})
        after = {}
        for t, other in ((shop, neighbor), (neighbor, shop)):
            retained = snapshot[t.id] if mode == "baseline" else selected[t.id] if mode == "inventory" else set()
            after[t.name] = observed(t, recovered, retained)
            editor = editors[t.id]
            require(recovered.call("GET", t.path + "/schema", editor.secret) == t.schema, "Restored definition differs")
            expected = {t.keys[label].id: t.keys[label].role for label in retained}
            expected[editor.id] = "editor"
            require(t.catalog(recovered, editor) == expected, "Recovered credential inventory differs")
            other.check(recovered, editor, False)
            if mode == "default":
                t.check(source, editor, False)
                issued = recovered.call("POST", t.path + "/keys", editor.secret, {"role": "role:catalog"})
                new = Key(issued["id"], issued["role"], issued["key"])
                t.check(recovered, new, True)
                t.check(source, new, False)
                other.check(recovered, new, False)
                recovered.call("DELETE", t.path + "/keys/" + new.id, editor.secret)
                t.check(recovered, new, False)
            recovered.call("PATCH", t.path, editor.secret, {"status": "archived"}, expected=403)
        if mode == "default":
            retire_recovered_editor(recovered, source, shop, neighbor, editors, receipt, ops)
    for t in tenants:
        require(current[t.id] == t.catalog(source, t.keys["editor"]) and
                before[t.name] == observed(t, source, source_labels[t.id]), "Recovery altered source access")
    return {
        "result": "passed", "mode": mode, "projects": 2, "archived_at_backup": 1,
        "source_after_revocation_http": before, "recovered_historical_and_post_snapshot_http": after,
        "approved_inventory_entries": sum(map(len, selected.values())) if mode == "inventory" else 0,
        "source_access_preserved": True, "frozen_definitions_preserved": True,
        "creation_replay_returned_historical_pair": mode == "baseline",
        "cross_project_editor_http": 403, "archived_reader_http": 403,
        "offline_editor": {"projects": 2, "includes_archived": True, "file_mode": "0600",
                           "dual_homed_api": {"issued_keys": 0, "receipt_created": False, "second_network_internal": True},
                           "concurrent_main_project_attempts": 2, "successful_competing_issuances": 1,
                           "retired_receipt_retry": "refused", "replacement_editor_retained": True,
                           "same_file_retry": "same credential", "new_destination_with_editor": "refused",
                           "fresh_scoped_key_issue_and_revoke": True} if mode == "default" else None,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--source-core", type=executable)
    parser.add_argument("--ops-dir", type=Path, default=ROOT / "ops")
    parser.add_argument("--go", default="go")
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--baseline", action="store_true", help="Verify historical behavior using previous restore scripts")
    choice.add_argument("--inventory", action="store_true", help="Retain only entries explicitly approved by the live source")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    mode = "baseline" if args.baseline else "inventory" if args.inventory else "default"
    signal.signal(signal.SIGTERM, interrupt)
    ops = args.ops_dir.resolve()
    result = run_private_restore(args.core, ops, args.go, partial(scenario, mode=mode, ops=ops), args.source_core)
    helpers = {"default": ["recover-editor.sh", "recover_editor.py"], "inventory": ["restore-key-inventory.py"]}
    if mode in helpers:
        result["host_helper_sha256"] = {name: hashlib.sha256((ops / name).read_bytes()).hexdigest()
                                        for name in helpers[mode]}
    report = json.dumps(result, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")
