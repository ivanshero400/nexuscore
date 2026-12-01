#!/usr/bin/env python3
"""Exercise a frozen cold-chain dispatch project over the native API and disposable PostgreSQL."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import signal

from coldchain_cases import scenarios
from coldchain_contention import snapshot, run_contention
from coldchain_interrupted import run_interrupted
from coldchain_load import run_load
from coldchain_recovery import run_recovery
from local_client import Api, Project
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core
from run_queue_recovery import local_docker, wait_database


ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "examples/coldchain/spec.json"


def verify_database_restart(fixture, project, dispatch, inspected_receipt):
    prior = snapshot(project, project.editor)
    fixture.crash()
    fixture.start_database()
    wait_database(local_docker(), fixture.container)
    origin, _ = fixture.start_replica()
    with closing(Api(origin, project.editor.token)) as reader, closing(Api(origin, dispatch.token)) as ops:
        recovered = snapshot(project, reader)
        verify(recovered == prior, "PostgreSQL crash recovery changed the acknowledged business records")
        ids = inspected_receipt["record_ids"]
        seal = recovered["seals"][ids["seal"]]["code"]
        body = {"order": ids["claim"], "lot": ids["stock"], "lane": ids["capacity"], "account": ids["debit"],
                "inspect": True, "seal": seal}
        receipt = ops.call("POST", project.path + "/operations/dispatch", body,
                           headers={"Idempotency-Key": seal + "-book"})
        verify(receipt == {"steps": ids} and snapshot(project, reader) == prior,
               "An acknowledged dispatch replay changed its receipt or state after database recovery")
    return {"postgres_kill_signal": "SIGKILL", "unchanged_rows": {k: len(v) for k, v in prior.items()},
            "original_nine_step_receipt_replayed": True}


def exercise(binary):
    spec = json.loads(SPEC.read_bytes())
    with private_database_core(binary) as fixture:
        started = datetime.now(timezone.utc)
        project = Project(fixture.base, fixture.admin, "coldchain")
        with closing(project.editor), closing(project.deploy):
            version = project.provision(spec)
            revision = project.editor.call("POST", project.path + "/freeze", {})
            verify(revision["mode"] == "production" and revision["version"] == version, "Project must be frozen")
            replica, _ = fixture.start_replica()
            with closing(project.issue("operation:dispatch")) as dispatch:
                report = {"started_utc": started.isoformat(), "core_sha256": hashlib.sha256(Path(binary).read_bytes()).hexdigest(),
                          "spec_file_sha256": hashlib.sha256(SPEC.read_bytes()).hexdigest(),
                          "frozen_version": version, "frozen_digest": revision["digest"], "resources": len(spec["resources"]),
                          "workflow_step_order": [s["name"] for s in spec["workflows"]["dispatch"]["steps"]]}
                report["cases"] = scenarios(project, dispatch, spec, fixture)
                report["contention"] = run_contention(project, replica, dispatch.token)
                report["interrupted_before_commit"] = run_interrupted(fixture, project, dispatch.token)
                report["lost_reply_after_commit"] = run_recovery(fixture, project, dispatch.token)
                report["load"] = run_load(project, replica, dispatch.token)
                report["database_crash"] = verify_database_restart(fixture, project, dispatch, report["cases"]["inspected"])
                report["status"] = "passed"
                report["completed_utc"] = datetime.now(timezone.utc).isoformat()
                result = fixture.serialize_report(report)
                verify(all(secret not in result for secret in (project.editor.token, project.deploy.token, dispatch.token)),
                       "A project credential appeared in the test report")
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--core", required=True, type=executable)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = exercise(args.core)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
