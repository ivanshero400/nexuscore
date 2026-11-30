#!/usr/bin/env python3
"""Tick one project's declarative schedules using a scheduler-only credential."""
import sys
import time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"sdk/python"))
from nexuscore import NexusClient, NexusError
client = NexusClient.from_env()
while True:
    try:
        client._request("POST", client._project_path + "/schedules/tick", {})
    except NexusError as err:
        print("Scheduler HTTP status", err.status, file=sys.stderr, flush=True)
        if err.status in (401, 403): sys.exit(1)
    except OSError:
        print("Scheduler connection unavailable", file=sys.stderr, flush=True)
    time.sleep(30)
