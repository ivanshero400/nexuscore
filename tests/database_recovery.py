"""Observe a live NexusCore API across loss and recovery of its PostgreSQL server."""

from contextlib import ExitStack
from datetime import datetime, timezone
import json
import time

from local_client import Api, Project
from run_queue_recovery import FixtureError


def require(condition, message):
    if not condition:
        raise FixtureError(message)


def error_code(status, payload):
    require(status >= 400, f"Expected an HTTP error, received {status}")
    error = json.loads(payload)["error"]
    require(isinstance(error.get("message"), str) and error["message"], "Missing public error message")
    return error["code"]


def exercise(base, admin, crash, start_database, core_alive):
    spec = {"resources": [{"name": "receipts", "fields": [{"name": "reference", "type": "text",
                                                           "required": True}]}]}
    with ExitStack() as stack:
        health = Api(base)
        stack.callback(health.close)
        tenants = []
        for label in ("first", "second"):
            p = Project(base, admin, "database-crash-" + label)
            stack.callback(p.editor.close)
            stack.callback(p.deploy.close)
            p.provision(spec)
            writer = p.issue("writer")
            stack.callback(writer.close)
            p.editor.call("POST", p.path + "/freeze", {})
            schema = p.editor.call("GET", p.path + "/schema")
            require(schema["mode"] == "production", "Project did not freeze")
            records = {}
            for n in range(12):
                ref = f"{label}-{n}"
                records[ref] = submit(writer, p, ref)
            tenants.append((p, writer, schema, records))

        require(health.call("GET", "/healthz") == {"status": "ok"}, "Initial readiness failed")
        crash()
        require(core_alive(), "Core exited when PostgreSQL stopped")
        status, payload = health.raw("GET", "/healthz")
        require((status, error_code(status, payload)) == (503, "database_unavailable"),
                "Health check failed to signal the database outage")
        outage = []
        for p, writer, _, _ in tenants:
            status, payload = writer.raw("POST", p.data("receipts"), {"reference": "during-outage"},
                                         headers={"Idempotency-Key": "during-outage"})
            outage.append((status, error_code(status, payload)))

        start = time.monotonic()
        start_database()
        deadline = start + 45
        while time.monotonic() < deadline:
            require(core_alive(), "Core exited during database recovery")
            status, payload = health.raw("GET", "/healthz")
            if status == 200 and json.loads(payload) == {"status": "ok"}:
                break
            require((status, error_code(status, payload)) == (503, "database_unavailable"),
                    "Unexpected recovery health response")
            time.sleep(.05)
        else:
            raise AssertionError("Database readiness did not recover within 45 seconds")
        ready_ms = (time.monotonic() - start) * 1000

        first_read_ms = None
        for p, writer, schema, records in tenants:
            actual = writer.call("GET", p.data("receipts", limit=100))
            if first_read_ms is None:
                first_read_ms = (time.monotonic() - start) * 1000
            require(len(actual) == len(records) and {r["id"]: r for r in actual} ==
                    {r["id"]: r for r in records.values()}, "Committed project records changed")
            require(p.editor.call("GET", p.path + "/schema") == schema, "Frozen definition changed")
            for ref, record in records.items():
                require(submit(writer, p, ref) == record, "Committed idempotency receipt changed")
            recovered = submit(writer, p, "during-outage")
            require(submit(writer, p, "during-outage") == recovered, "Retried write changed on replay")
            status, payload = writer.raw("POST", p.data("receipts"), {"reference": "changed"},
                                         headers={"Idempotency-Key": "during-outage"})
            require((status, error_code(status, payload)) == (409, "idempotency_conflict"),
                    "An incompatible replay should conflict")
            actual = writer.call("GET", p.data("receipts", limit=100))
            require(len(actual) == len(records) + 1 and sum(r == recovered for r in actual) == 1,
                    "Retried write did not create exactly one record")
        for i, (p, _, _, _) in enumerate(tenants):
            other_writer = tenants[1-i][1]
            other_writer.call("GET", p.data("receipts"), expect=(403,))
        require(core_alive(), "Core process did not survive")
        require(all(response == (503, "database_unavailable") for response in outage),
                f"Valid project writes during a stopped database returned {outage}, expected 503 database_unavailable")
        return {
            "measured_at_utc": datetime.now(timezone.utc).isoformat(),
            "postgres_stop": "SIGKILL", "core_restarts": 0, "frozen_projects": len(tenants),
            "acknowledged_records_recovered": sum(len(records) for _, _, _, records in tenants),
            "original_idempotent_replays_verified": sum(len(records) for _, _, _, records in tenants),
            "outage_health_status": 503, "outage_write_statuses": [code for code, _ in outage],
            "outage_write_error": outage[0][1],
            "rejected_writes_retried_once_per_project": len(tenants),
            "restart_command_to_health_ms": round(ready_ms, 3),
            "restart_command_to_first_verified_project_list_ms": round(first_read_ms, 3),
        }


def submit(writer, project, ref):
    return writer.call("POST", project.data("receipts"), {"reference": ref},
                       headers={"Idempotency-Key": ref})
