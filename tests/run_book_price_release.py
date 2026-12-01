#!/usr/bin/env python3
"""Exercise signed server-side bookstore price changes on two frozen projects and two replicas."""

import argparse
from contextlib import closing, ExitStack
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory

from book_price_interrupt import interrupt_quote, price_worker_shim
from book_price_traffic import NEIGHBOR, PRIMARY_AFTER, PRIMARY_BEFORE, QUOTE_CASES, run_book_price_traffic
from local_client import Api, Project
from release_recovery import receipt, release, sign
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core


def price_spec(expression):
    return {"resources": [{"name": "books", "fields": [
        {"name": "title", "type": "text", "required": True},
        {"name": "unit_price_minor", "type": "integer", "required": True},
    ]}], "functions": {"quote": {"arity": 2, "expression": expression}}}


def prepare_release(project, state, expression, directory, private_key, signer, name, origin):
    target = deepcopy(state["spec"])
    target["functions"]["quote"]["expression"] = expression
    version = state["version"] + 1
    plan = project.editor.call("POST", project.path + "/schema/plan", {"base_version": state["version"], "spec": target})
    verify(plan["requires_signed_release"] and plan["digest"] != state["digest"], "Expected a signed price change")
    envelope = sign(signer, private_key, directory, name, project.path.rsplit("/", 1)[1], state, target)

    def apply():
        status, applied = release(origin, project, envelope)
        verify(status == 200 and applied.get("version") == version and applied.get("digest") == plan["digest"],
               "Signed price change did not install the planned definition")
        return version

    return apply, envelope


def exercise(fixture, peer, directory, private, worker, signer):
    projects, stores, rows, initial_history, frozen = {}, {}, {}, {}, {}
    with ExitStack() as clients:
        for name, expression in (("primary", PRIMARY_BEFORE), ("neighbor", NEIGHBOR)):
            project = Project(fixture.base, fixture.admin, "pricing-" + name)
            projects[name] = project
            clients.callback(project.editor.close)
            clients.callback(project.deploy.close)
            project.provision(price_spec(expression))
            rows[name] = []
            for i, amount in enumerate(sorted({price for price, _ in QUOTE_CASES})):
                rows[name].append(project.editor.call("POST", project.data("books"),
                                                      {"title": f"{name} book {i+1}", "unit_price_minor": amount}))
            frozen[name] = project.editor.call("POST", project.path + "/freeze", {})
            initial_history[name] = project.editor.call("GET", project.path + "/versions")
            quote = clients.enter_context(closing(project.issue("function:quote")))
            stores[name] = (project.path + "/functions/quote", quote.token, frozen[name]["version"])
            quote.call("GET", project.data("books"), expect=(403,))

        main, neighbor = projects["primary"], projects["neighbor"]
        # A backend holds the scoped price key and supplies the catalog price to the function.
        for name, foreign in (("primary", "neighbor"), ("neighbor", "primary")):
            with closing(Api(peer, stores[name][1])) as service:
                body = service.call("POST", stores[foreign][0], {"args": ["299", "2"]}, expect=(403,))
                verify(body["error"]["code"] == "forbidden", "A quote key crossed the project boundary")

        apply, first = prepare_release(main, frozen["primary"], PRIMARY_AFTER, directory, private, signer, "discount", peer)
        status, refusal = release(peer, neighbor, first)
        verify(status == 403 and refusal["error"]["code"] == "invalid_release", "Neighbor accepted a foreign envelope")
        traffic = run_book_price_traffic((fixture.base, peer), stores, apply)
        current = main.editor.call("GET", main.path + "/schema")
        receipt(release(fixture.base, main, first), current["version"], "discount replay")
        route, key, _ = stores["primary"]
        stores["primary"] = (route, key, current["version"])
        reset, second = prepare_release(main, current, PRIMARY_BEFORE, directory, private, signer, "restore-price", fixture.base)
        crash = interrupt_quote(fixture, peer, directory, worker, stores, reset)
        final_version = current["version"] + 1
        receipt(release(peer, main, second), final_version, "price restoration replay")
        histories = {}
        for name, project in projects.items():
            for origin in (fixture.base, peer):
                with closing(Api(origin, project.editor.token)) as editor:
                    state = editor.call("GET", project.path + "/schema")
                    history = editor.call("GET", project.path + "/versions")
                    verify(state["mode"] == "production" and state["spec"] == frozen[name]["spec"] and
                           state["digest"] == frozen[name]["digest"], "Final definition or freeze state changed unexpectedly")
                    if name == "primary":
                        verify(state["version"] == final_version and history[2:] == initial_history[name]
                               and [h["digest"] for h in history[:2]] == [state["digest"], current["digest"]],
                               "Expected exactly two effective signed pricing revisions")
                    else:
                        verify(state == frozen[name] and history == initial_history[name],
                               "Neighbor's definition or history changed")
                    histories[name] = [entry["version"] for entry in history]
                    observed = editor.call("GET", project.data("books"))
                    verify(sorted(observed, key=lambda b: b["id"]) == sorted(rows[name], key=lambda b: b["id"]),
                           "Catalog rows changed during pricing updates")
                with closing(Api(origin)) as public:
                    verify(public.call("GET", "/healthz") == {"status": "ok"}, "Unhealthy pricing replica")

        return {"result": "passed", "traffic": traffic, "worker_interruption": crash, "version_history": histories,
                "catalog_rows_retained": {name: len(items) for name, items in rows.items()},
                "other_project_quote_http": 403, "foreign_signed_update_http": 403,
                "signed_updates_replayed": 2, "healthy_replicas": 2}


def run(core, worker, signer):
    started = datetime.now(timezone.utc).isoformat()
    with TemporaryDirectory(prefix="nexus-price-", dir="/tmp") as temp:
        directory = Path(temp)
        private, public = directory / "release.key", directory / "release.pub"
        subprocess.run([signer, "keygen", "-private", private, "-public", public], check=True, timeout=10,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shim = price_worker_shim(directory, worker)
        with private_database_core(core, worker_binary=str(shim), release_public_key=public) as fixture:
            peer, _ = fixture.start_replica()
            report = exercise(fixture, peer, directory, private, worker, signer)
            report["started_utc"] = started
            report["completed_utc"] = datetime.now(timezone.utc).isoformat()
            report["binary_sha256"] = {name: hashlib.sha256(Path(path).read_bytes()).hexdigest()
                                       for name, path in (("core", core), ("worker", worker), ("signer", signer))}
            return fixture.serialize_report(report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--worker", type=executable, required=True)
    parser.add_argument("--signer", type=executable, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args.core, args.worker, args.signer)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
