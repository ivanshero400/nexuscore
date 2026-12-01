#!/usr/bin/env python3
"""Compare the published function request contract with ordinary scoped HTTP calls."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import http.client
import json
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory

from local_client import Project, local_address
from release_recovery import audit
from releases import verify
from run_database_recovery import executable, interrupt, private_database_core


HEADER = "Nexus-Definition-Version"
# Raw JSON preserves member spelling and ordering, including repeated names.
VALID = (
    ("lowercase", '{"args":["375"]}', "375"),
    ("escaped_lowercase", r'{"\u0061rgs":["125"]}', "125"),
    ("leading_plus_and_zeroes", '{"args":["+00125"]}', "125"),
    ("signed_minimum", '{"args":["-9223372036854775808"]}', "-9223372036854775808"),
    ("signed_maximum", '{"args":["9223372036854775807"]}', "9223372036854775807"),
)
AMBIGUOUS = (
    ("initial_capital", '{"Args":["375"]}', "375"),
    ("uppercase", '{"ARGS":["375"]}', "375"),
    ("repeated", '{"args":["125"],"args":["375"]}', "375"),
    ("case_collision", '{"args":["125"],"Args":["375"]}', "375"),
    ("escaped_repeat", r'{"args":["125"],"\u0061rgs":["375"]}', "375"),
)
INVALID = (
    ("extra_member", '{"args":["125"],"other":[]}', None),
    ("missing_args", '{}', None),
    ("wrong_arity", '{"args":[]}', None),
    ("numeric_item", '{"args":[125]}', None),
    ("above_signed_maximum", '{"args":["9223372036854775808"]}', None),
)


def exercise(fixture, legacy):
    project = Project(fixture.base, fixture.admin, "function-arguments")
    functions = {"quote": {"arity": 1, "expression": "arg0"},
                 "base_fee": {"arity": 0, "expression": "125"}}
    with closing(project.editor), closing(project.deploy):
        project.provision({"resources": [], "functions": functions})
        frozen = project.editor.call("POST", project.path + "/freeze", {})
        version = frozen["version"]
        verify(frozen["mode"] == "production", "Expected a frozen project")
        with closing(project.issue("function:quote")) as scoped:
            doc = scoped.call("GET", project.path + "/openapi")
            verify(doc["info"]["version"] == str(version) and "/functions/base_fee" not in doc["paths"],
                   "The public contract used the wrong revision or advertised another function")
            operation = doc["paths"]["/functions/quote"]["post"]
            input_schema = operation["requestBody"]["content"]["application/json"]["schema"]
            prop = input_schema["properties"]["args"]
            verify(input_schema["type"] == "object" and input_schema["additionalProperties"] is False
                   and input_schema["required"] == ["args"] and set(input_schema["properties"]) == {"args"}
                   and prop["type"] == "array" and prop["minItems"] == prop["maxItems"] == 1
                   and prop["items"]["type"] == "string", "Unexpected function argument schema")
            header = operation["responses"]["200"]["headers"][HEADER]
            verify(header["required"] is True and header["schema"]["type"] == "integer",
                   "OpenAPI omitted the version selected by a successful invocation")

            ambiguous = [(label, raw, result if legacy else None) for label, raw, result in AMBIGUOUS]
            checks = [*VALID, *ambiguous, *INVALID]
            outcomes = {}
            event = "function.requested quote"
            initial = previous = audit(project.editor, project)[event]
            with closing(http.client.HTTPConnection(*local_address(fixture.base), timeout=10)) as connection:
                headers = {"Authorization": "Bearer " + scoped.token, "Content-Type": "application/json"}
                for label, raw, result in checks:
                    connection.request("POST", project.path + "/functions/quote", body=raw.encode(), headers=headers)
                    reply = connection.getresponse()
                    body = json.loads(reply.read())
                    selected = reply.getheader(HEADER)
                    if result is None:
                        code = body.get("error", {}).get("code")
                        verify(reply.status == 400 and code == "invalid_arguments" and selected is None,
                               f"{label}: expected a structured HTTP 400 without a revision, received HTTP {reply.status}")
                        outcome = {"error": code}
                    else:
                        verify(reply.status == 200 and body == {"result": result} and selected == str(version),
                               f"{label}: expected HTTP 200 for the frozen calculation, received HTTP {reply.status}")
                        outcome = {"result": body["result"]}
                    count = audit(project.editor, project)[event]
                    verify(count - previous == int(result is not None), f"{label}: unexpected number of admitted calls")
                    outcomes[label] = {"http": reply.status, "version_header": selected,
                                       "function_audit_delta": count - previous, **outcome}
                    previous = count

        with closing(project.issue("function:base_fee")) as fee:
            posted, raw, headers = fee.raw_with_headers("POST", project.path + "/functions/base_fee", {"args": []})
            fee_result = json.loads(raw)
            verify(posted == 200 and fee_result == {"result": "125"} and headers.get(HEADER) == str(version),
                   "Empty argument array did not invoke the zero-arity function")
            verify(audit(project.editor, project)["function.requested base_fee"] == 1,
                   "Expected one zero-arity function audit entry")
    return {"result": "passed", "mode": "legacy" if legacy else "strict", "frozen_version": version,
            "scoped_request_schema": input_schema, "quote_function_audit_delta": previous - initial,
            "quote_requests": outcomes,
            "empty_array_on_zero_arity": {"http": posted, "result": fee_result["result"],
                                         "version_header": headers.get(HEADER), "function_audit_delta": 1}}


def offline_worker(worker, legacy):
    source = Path(__file__).resolve().parents[1] / "cmd/nexus-worker/testdata/double.hex"
    module = bytes.fromhex(source.read_text(encoding="ascii"))
    results = {}
    with TemporaryDirectory() as directory:
        path = Path(directory) / "double.wasm"
        path.write_bytes(module)
        command = [worker, "-module", path, "-sha256", hashlib.sha256(module).hexdigest()]
        for label, raw, amount in (VALID[0], AMBIGUOUS[2]):
            proc = subprocess.run(command, input=raw, capture_output=True, text=True, timeout=5)
            if label == "lowercase" or legacy:
                expected = str(2 * int(amount))
                verify(proc.returncode == 0 and json.loads(proc.stdout) == {"result": expected},
                       "Offline worker returned the wrong double")
                results[label] = {"exit": 0, "result": expected}
            else:
                verify(proc.returncode == 1 and not proc.stdout and "expected one JSON object" in proc.stderr,
                       "Offline worker accepted repeated arguments or failed for another reason")
                results[label] = {"exit": 1, "result": None}
    return results


def run(core, worker, legacy):
    with private_database_core(core, worker_binary=worker) as fixture:
        evidence = exercise(fixture, legacy)
        evidence["offline_worker"] = offline_worker(worker, legacy)
        evidence["completed_utc"] = datetime.now(timezone.utc).isoformat()
        evidence["binary_sha256"] = {name: hashlib.sha256(Path(path).read_bytes()).hexdigest()
                                     for name, path in (("core", core), ("worker", worker))}
        return fixture.serialize_report(evidence)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--worker", type=executable, required=True)
    parser.add_argument("--legacy", action="store_true", help="Compare the previous release's argument decoding")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args.core, args.worker, args.legacy)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
