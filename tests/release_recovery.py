"""Public HTTP scenario for signed release receipts across native API process loss."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import signal
import subprocess
import threading
import time

from local_client import Api, Project
from lost_response import drop_committed_response
from releases import verify


def sign(signer, private_key, directory, name, project_id, base, spec, *, write_fence=None):
    manifest = {"project": project_id, "environment": "production", "base_version": base["version"],
                "base_digest": base["digest"], "spec": spec,
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()}
    if write_fence is not None:
        manifest["write_fence"] = write_fence
    source, output = directory / (name + ".manifest.json"), directory / (name + ".signed.json")
    source.write_text(json.dumps(manifest), encoding="utf-8")
    subprocess.run([signer, "sign", "-private", private_key, "-manifest", source, "-out", output],
                   check=True, timeout=15, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)
    return json.loads(output.read_bytes())


def added(spec, field):
    changed = deepcopy(spec)
    changed["resources"][0]["fields"].append({"name": field, "type": "text"})
    return changed


def release(base, project, envelope):
    with closing(Api(base, project.deploy.token)) as deploy:
        status, raw = deploy.raw("POST", project.path + "/releases", envelope)
    return status, json.loads(raw)


def receipt(reply, version, phase):
    status, data = reply
    verify(status == 200 and data == {"version": version, "replayed": True},
           f"{phase}: expected an HTTP 200 replay receipt for version {version}, received HTTP {status}")


def audit(editor, project):
    return Counter(row["event"] for row in editor.call("GET", project.path + "/audit"))


def exercise(fixture, signer, private_key, directory):
    """Return nonsecret observations; runner owns the disposable database, keypair and directory."""
    started = datetime.now(timezone.utc).isoformat()
    directory = Path(directory)
    with ExitStack() as clients:
        def client(base, key):
            return clients.enter_context(closing(Api(base, key)))

        projects = []
        rows = []
        states = []
        spec = {"resources": [{"name": "tickets", "fields": [{"name": "title", "type": "text", "required": True}]}]}
        for name in ("release-recovery", "release-neighbour"):
            project = Project(fixture.base, fixture.admin, name)
            projects.append(project)
            for connection in (project.editor, project.deploy):
                clients.callback(connection.close)
            project.provision(spec)
            rows.append(project.editor.call("POST", project.data("tickets"), {"title": name}))
            project.editor.call("POST", project.path + "/freeze", {})
            states.append(project.editor.call("GET", project.path + "/schema"))
        a, b = projects
        initial, neighbour = states
        verify(initial["mode"] == neighbour["mode"] == "production" and initial["digest"] == neighbour["digest"],
               "Expected independent frozen projects with the same initial definition")
        aid = a.path.rsplit("/", 1)[1]
        base_version = initial["version"]
        first_version = base_version + 1
        history_path = a.path + "/versions"
        initial_history = a.editor.call("GET", history_path)
        initial_events = audit(a.editor, a)
        b_history = b.editor.call("GET", b.path + "/versions")
        b_events = audit(b.editor, b)
        original = initial["spec"]
        effective_spec = added(original, "summary")

        def plan(editor, state, target):
            p = editor.call("POST", a.path + "/schema/plan", {"base_version": state["version"], "spec": target})
            verify(p["base_version"] == state["version"] and p["requires_signed_release"] is True,
                   "Expected a plan against the frozen version")
            return p

        no_change = plan(a.editor, initial, original)
        verify(no_change["digest"] == initial["digest"] and not no_change["changes"],
               "No-op plan did not predict the existing digest and zero changes")
        next_plan = plan(a.editor, initial, effective_spec)
        verify(next_plan["digest"] != initial["digest"], "Effective update did not predict a new definition digest")
        # The useful update is signed before the no-op; both envelopes must stay bound to this same base.
        noop = sign(signer, private_key, directory, "no-op", aid, initial, original)
        first = sign(signer, private_key, directory, "first-effective", aid, initial, effective_spec)
        peer_base, peer_process = fixture.start_replica()
        peer_editor = client(peer_base, a.editor.token)
        no_status, applied_noop = release(fixture.base, a, noop)
        noop_state = peer_editor.call("GET", a.path + "/schema")
        observed = noop_state["version"]
        verify(no_status == 200 and observed == base_version and applied_noop.get("version") == base_version and
               noop_state["digest"] == applied_noop.get("digest") == initial["digest"],
               f"Signed no-op: HTTP {no_status}, version after {observed}, receipt version {applied_noop.get('version')}; "
               f"expected unchanged version {base_version} and base digest")
        receipt(release(peer_base, a, noop), base_version, "no-op replay")
        after_noop_events = audit(peer_editor, a)
        verify(peer_editor.call("GET", history_path) == initial_history and
               after_noop_events["schema.applied"] == initial_events["schema.applied"] and
               after_noop_events["release.applied"] == initial_events["release.applied"] + 1,
               "No-op release or replay changed schema history or duplicated release audit")

        foreign_status, foreign_result = release(peer_base, b, first)
        verify(foreign_status == 403 and foreign_result["error"]["code"] == "invalid_release",
               "Valid signed envelope for project A was not rejected by project B")
        with closing(Api(peer_base, b.deploy.token)) as wrong_credential:
            wrong_credential.call("POST", a.path + "/releases", first, expect=(403,))

        start = time.monotonic()
        upstream = drop_committed_response(fixture.base, a.deploy.token, a.path + "/releases", first)
        ambiguous_ms = round((time.monotonic() - start) * 1000, 3)
        verify(upstream["version"] == first_version and upstream["digest"] == next_plan["digest"],
               "Forwarder did not observe a committed effective release on the original base")
        lost_at = time.monotonic()
        fixture.process.kill()
        verify(fixture.process.wait(timeout=5) == -signal.SIGKILL, "Original issuing core did not stop")
        migrated = peer_editor.call("GET", a.path + "/schema")
        verify(migrated == upstream and migrated["mode"] == "production",
               "Surviving API did not expose the exact confirmed update")
        original_row = rows[0]
        row_path = a.data("tickets", original_row["id"])
        row = peer_editor.call("GET", row_path)
        verify(row["id"] == original_row["id"] and row["title"] == original_row["title"] and row.get("summary") is None,
               "First migration changed existing row identity or content")
        first_replay = release(peer_base, a, first)
        receipt(first_replay, first_version, "lost-response retry on surviving core")
        reconcile_ms = round((time.monotonic() - lost_at) * 1000, 3)
        events = audit(peer_editor, a)
        verify(events["release.applied"] == initial_events["release.applied"] + 2 and
               events["schema.applied"] == initial_events["schema.applied"] + 1,
               "Lost-response retry introduced an extra version or audit entry")
        peer_editor.call("PATCH", row_path, {"summary": "preserved after failover"})

        replacement_base, replacement_process = fixture.start_replica()
        replacement_editor = client(replacement_base, a.editor.token)
        variants = ("category", "region")
        targets = [added(migrated["spec"], text) for text in variants]
        digests = [plan(peer_editor, migrated, target)["digest"] for target in targets]
        verify(len(set(digests)) == 2, "Competing signed updates must have different target digests")
        envelopes = [sign(signer, private_key, directory, text, aid, migrated, target)
                     for text, target in zip(variants, targets)]
        gate = threading.Barrier(2, timeout=5)
        def competing(index):
            gate.wait()
            dispatched = time.monotonic()
            reply = release((peer_base, replacement_base)[index], a, envelopes[index])
            return dispatched, time.monotonic() - dispatched, reply

        with ThreadPoolExecutor(max_workers=2) as workers:
            futures = [workers.submit(competing, i) for i in range(2)]
            attempts = [f.result(timeout=15) for f in futures]
        statuses = [attempt[2][0] for attempt in attempts]
        verify(sorted(statuses) == [200, 409],
               f"Competing signed updates from the same base returned HTTP {statuses}; expected one 200 and one 409")
        winner = statuses.index(200)
        loser = 1 - winner
        winner_reply = attempts[winner][2][1]
        loser_code = attempts[loser][2][1]["error"]["code"]
        final_version = first_version + 1
        verify(winner_reply["version"] == final_version and winner_reply["digest"] == digests[winner] and
               loser_code == "version_conflict", "Competing updates returned inconsistent winner or conflict")
        receipt(release(replacement_base, a, envelopes[winner]), final_version, "winning envelope replay")
        loser_status, loser_body = release(peer_base, a, envelopes[loser])
        verify(loser_status == 409 and loser_body["error"]["code"] == "version_conflict",
               "Losing package unexpectedly acquired a replay receipt")
        late_replay = release(replacement_base, a, first)
        receipt(late_replay, first_version, "replay original after newer winner")
        receipt(release(peer_base, a, noop), base_version, "replay no-op after newer winner")
        peer_editor.call("PATCH", row_path, {variants[winner]: "winning column"})
        final_rows = 0
        for editor in (peer_editor, replacement_editor):
            view = editor.call("GET", a.path + "/schema")
            verify(view == winner_reply, "Replaying an older receipt changed the active definition")
            history = editor.call("GET", history_path)
            verify(history[2:] == initial_history and [(v["version"], v["digest"]) for v in history[:2]] ==
                   [(final_version, digests[winner]), (first_version, next_plan["digest"])],
                   "Unexpected version history after no-op, competing releases or replay")
            data = editor.call("GET", a.data("tickets"))
            verify(data == [{**original_row, "summary": "preserved after failover", variants[winner]: "winning column"}],
                   "Final physical row differs from the original row with the two committed field changes")
            final_rows = len(data)
            changes = audit(editor, a)
            verify(changes["release.applied"] == initial_events["release.applied"] + 3 and
                   changes["schema.applied"] == initial_events["schema.applied"] + 2,
                   "Winning update, stale update or replay produced unexpected audit counts")
        with closing(Api(replacement_base, b.editor.token)) as b_editor:
            verify(b_editor.call("GET", b.path + "/schema") == neighbour and
                   b_editor.call("GET", b.path + "/versions") == b_history and
                   b_editor.call("GET", b.data("tickets")) == [rows[1]] and
                   audit(b_editor, b)["release.applied"] == b_events["release.applied"],
                   "Neighbour project changed during isolated releases")
        for base, process in ((peer_base, peer_process), (replacement_base, replacement_process)):
            with closing(Api(base)) as health:
                verify(process.poll() is None and health.call("GET", "/healthz") == {"status": "ok"},
                       "Surviving or replacement core failed readiness")
        return {
            "utc_start": started, "topology": "Loopback API replicas sharing one disposable PostgreSQL primary",
            "frozen_projects": 2, "initial_version": base_version,
            "noop": {"predicted_changes": len(no_change["changes"] or []), "http": no_status,
                     "version": observed, "original_digest_retained": True, "replay_version": base_version,
                     "new_history_entries": 0, "release_audit_increment": 1, "schema_audit_increment": 0},
            "effective_release_signed_before_noop": True,
            "ambiguous_delivery": {"upstream_version": upstream["version"], "downstream_response_lost": True,
                "forward_and_drop_ms": ambiguous_ms, "original_core_exit_signal": "SIGKILL",
                "survivor_http_on_exact_replay": first_replay[0], "replay_version": first_replay[1]["version"],
                "kill_to_verified_schema_row_and_receipt_ms": reconcile_ms},
            "competition": {"http_statuses": statuses, "dispatch_start_difference_ms": round(1000*abs(attempts[0][0]-attempts[1][0]), 3),
                "response_elapsed_ms": [round(1000*v[1], 3) for v in attempts], "winner": variants[winner],
                "loser_error_code": loser_code, "loser_repeat_http": loser_status, "winner_version": final_version},
            "original_receipt_after_newer_release": {"http": late_replay[0], "replayed": late_replay[1]["replayed"],
                                                       "version": late_replay[1]["version"], "active_version": final_version},
            "effective_history_entries_added": len(history)-len(initial_history),
            "schema_applied_audit_delta": changes["schema.applied"]-initial_events["schema.applied"],
            "release_applied_audit_delta": changes["release.applied"]-initial_events["release.applied"],
            "preserved_primary_rows_per_live_core": final_rows, "foreign_envelope_http": foreign_status,
            "unchanged_neighbour_rows": 1, "healthy_live_cores": 2,
        }
