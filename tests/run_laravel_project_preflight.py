#!/usr/bin/env python3
"""Exercise the full-definition gate and concurrent publication using the public source API."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from local_client import Project
from releases import verify
from run_database_recovery import executable, private_database_core
from run_standalone_flask import clean_env


ROOT = Path(__file__).resolve().parents[1]


def inspect_export(project, token, *options):
    run = subprocess.run([sys.executable, "-B", ROOT/"sdk/standalone/export_project.py", "--url", project.base,
                          "--project-id", project.path.split("/")[-1], *options], env={**clean_env(), "NEXUS_PROJECT_KEY":token},
                         stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    verify(token.encode() not in run.stdout + run.stderr, "The operator credential appeared in a response")
    return run.returncode, json.loads(run.stdout or run.stderr)


def run(args, work):
    blocked_spec = json.loads(args.unsupported_spec.read_bytes())
    with private_database_core(args.core) as src:
        shop = Project(src.base, src.admin, "full-definition-gate")
        with closing(shop.editor), closing(shop.deploy):
            shop.provision(blocked_spec)
            installed = shop.editor.call("POST", shop.path + "/freeze", {})
            status, plan = inspect_export(shop, shop.editor.token, "--plan")
            dest = work/"unsupported"
            applied, second = inspect_export(shop, shop.editor.token, "--out", dest)
            verify(status == applied == 2 and plan == second and not plan["supported"] and not dest.exists(),
                   "A partial backend was published or the plan disagrees with the apply decision")
            for kind in ("workflows", "functions", "schedules", "triggers"):
                for key in blocked_spec.get(kind, {}):
                    verify(any(x["path"] == f"/spec/{kind}/{key}" for x in plan["issues"]),
                           "A declared unsupported module was omitted")
            verify(shop.editor.call("GET", shop.path + "/schema") == installed, "Export mutated the native project")
        simple = Project(src.base, src.admin, "atomic-project-publish")
        with closing(simple.editor), closing(simple.deploy):
            simple.provision(json.loads((ROOT/"sdk/standalone/examples/publisher-project.json").read_bytes()))
            dev, rejection = inspect_export(simple, simple.editor.token, "--plan")
            verify(dev == 2 and any(i["code"] == "project_not_frozen" for i in rejection["issues"]), "Expected a frozen deployment")
            simple.editor.call("POST", simple.path + "/freeze", {})
            with closing(simple.issue("role:east")) as east:
                status, err = inspect_export(simple,east.token,"--out",work/"projected")
            verify(status == 1 and err["error"]["code"] == "source_unavailable" and not (work/"projected").exists(),
                   "A scoped reader's projected view could be exported as the whole definition")
            output = work/"racing"
            with ThreadPoolExecutor(max_workers=4) as pool:
                runs = list(pool.map(lambda _:inspect_export(simple, simple.editor.token, "--out", output),range(4)))
            verify(sum(code==0 and rep["supported"] for code,rep in runs)==1 and
                   sum(code==1 and rep["error"]["code"]=="destination_exists" for code,rep in runs)==3,
                   "Concurrent exports did not select exactly one publisher")
            manifest = json.loads((output/"manifest.json").read_bytes())
            verify(hashlib.sha256((output/"database/migrations/001_initial.sql").read_bytes()).hexdigest()==manifest["migration_sha256"]
                   and not list(work.glob(".nexus-project-*")), "Published an incomplete release or left staging behind")
        return {"status":"passed","core_sha256":hashlib.sha256(Path(args.core).read_bytes()).hexdigest(),
                "completed_utc":datetime.now(timezone.utc).isoformat(),"unsupported_definition_digest":installed["digest"],
                "unsupported_plan":plan,"partial_release_published":False,"development_export_refused":True,
                "scoped_schema_export_refused":True,"concurrent_publishers":len(runs),"published":1}


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core",required=True,type=executable)
    parser.add_argument("--unsupported-spec", type=Path, default=ROOT / "tests/testdata/ebook-market-project.json")
    parser.add_argument("--output",type=Path)
    args=parser.parse_args()
    with TemporaryDirectory(prefix="nexus-project-preflight-") as folder:
        result=json.dumps(run(args,Path(folder)),indent=2)+"\n"
    if args.output:
        args.output.write_text(result,encoding="utf-8")
    print(result,end="")
