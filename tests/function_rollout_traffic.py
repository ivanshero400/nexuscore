"""Measure ordinary function calls across two API replicas during signed updates."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import json
import threading
import time

from load import percentiles
from local_client import Api, Project
from release_recovery import release, sign
from releases import verify


def observe_calls(base, path, key, ready, acknowledged, stop, old, new):
    observations = []
    post_ack = 0
    with closing(Api(base, key)) as caller:
        # A single client per process avoids competing for its project's one worker slot.
        while not stop.is_set() and post_ack < 12:
            if len(observations) >= 256:
                raise AssertionError("Signed update did not finish within the observation window")
            after = acknowledged.is_set()
            sent = time.monotonic_ns()
            status, raw, headers = caller.raw_with_headers("POST", path, {"args": ["7"]})
            received = time.monotonic_ns()
            verify(status == 200, f"Ordinary invocation on a rollout replica returned HTTP {status}")
            reply = json.loads(raw)
            if reply == {"result": str(7 * old)}:
                revision = old
            elif reply == {"result": str(7 * new)}:
                revision = new
            else:
                raise AssertionError("Returned calculation matched neither deployed formula")
            verify(headers.get("Nexus-Definition-Version") == str(revision),
                   "Function response version disagrees with the formula that produced its result")
            observations.append((sent, received, revision))
            if len(observations) == 8:
                ready.set()
            if after:
                post_ack += 1
    return observations


def summarize(observations, dispatch, ack, old, new):
    counts = Counter()
    last = old
    for sent, received, observed in observations:
        verify(observed >= last, "Sequential calls on a replica went back to the previous revision")
        last = observed
        if received < dispatch:
            verify(observed == old, "A call returned the new value before dispatch of its signed release")
            counts["before_release"] += 1
        elif sent > ack:
            verify(observed == new, "A call started after acknowledgement and returned the previous value")
            counts["after_acknowledgement"] += 1
        elif observed == old:
            counts["overlap_old"] += 1
        else:
            counts["overlap_new"] += 1
    verify(counts["before_release"] >= 8 and counts["after_acknowledgement"] >= 12,
           "Insufficient observations on either side of release acknowledgement")
    return {label: counts[label] for label in
            ("before_release", "overlap_old", "overlap_new", "after_acknowledgement")}


def run_traffic(fixture, peer_base, signer, private_key, directory):
    project = Project(fixture.base, fixture.admin, "function-rollout-traffic")
    origins = (fixture.base, peer_base)
    spec = {"resources": [], "functions": {"price": {"arity": 1, "expression": "arg0 * 1"}}}
    with closing(project.editor), closing(project.deploy):
        project.provision(spec)
        state = project.editor.call("POST", project.path + "/freeze", {})
        verify(state["version"] == 1 and state["mode"] == "production", "Expected initial frozen revision one")
        project_id = project.path.rsplit("/", 1)[1]
        windows, timings = [], []
        with closing(project.issue("function:price")) as scoped, ThreadPoolExecutor(max_workers=2) as pool:
            for old in range(1, 7):
                new = old + 1
                target = deepcopy(state["spec"])
                target["functions"]["price"]["expression"] = f"arg0 * {new}"
                envelope = sign(signer, private_key, directory, f"traffic-{new}", project_id, state, target)
                ready = [threading.Event(), threading.Event()]
                acknowledged, stop = threading.Event(), threading.Event()
                workers = [pool.submit(observe_calls, origin, project.path + "/functions/price", scoped.token,
                                       marker, acknowledged, stop, old, new) for origin, marker in zip(origins, ready)]
                try:
                    for marker, worker in zip(ready, workers):
                        if not marker.wait(5):
                            if worker.done():
                                worker.result()
                            raise AssertionError("A replica did not complete its warm-up calls")
                    deploy_replica = old % 2
                    dispatch = time.monotonic_ns()
                    status, state = release(origins[deploy_replica], project, envelope)
                    ack = time.monotonic_ns()
                    verify(status == 200 and state.get("version") == new and state.get("spec") == target,
                           f"Signed release for revision {new} failed (HTTP {status})")
                    acknowledged.set()
                    samples = [worker.result(timeout=8) for worker in workers]
                finally:
                    stop.set()
                for lane in samples:
                    timings.extend((end - start) / 1e9 for start, end, _ in lane)
                windows.append({"from_version": old, "to_version": new, "deploy_replica": deploy_replica + 1,
                                "release_ack_ms": round((ack - dispatch) / 1e6, 3),
                                "replicas": [summarize(lane, dispatch, ack, old, new) for lane in samples]})
        with closing(Api(peer_base, project.editor.token)) as peer:
            for editor in (project.editor, peer):
                verify(editor.call("GET", project.path + "/schema") == state, "Replicas disagree on final definition")
                versions = editor.call("GET", project.path + "/versions")
                verify([v["version"] for v in versions] == list(range(7, 0, -1)), "Unexpected rollout version history")
        return {"signed_updates": len(windows), "successful_calls": len(timings), "http_errors": 0,
                "successful_call_latency_ms": percentiles(timings), "windows": windows}
