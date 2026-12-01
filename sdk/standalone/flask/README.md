# Run your exported functions with Flask

This project contains the expression functions selected from one frozen NexusCore definition. Read `manifest.json` for their names, arities, source project ID, revision and source definition digest. The HTTP service runs on Python and Flask. You can stop the source NexusCore and its database after export.

## Start locally

Use Python 3.11 or newer on Linux. From the directory containing `app.py`, create a virtual environment and install the pinned Flask version.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Give each enabled function its own new server-side bearer key. The following command creates a private file outside the project and preserves an existing file. Supply its absolute path to the service and to the trusted calling backend.

```sh
export NEXUS_EXPORT_KEYS_FILE="$(pwd)/../function-keys.json"
.venv/bin/python - <<'PY'
import json, os, secrets
from pathlib import Path

names = json.loads(Path("manifest.json").read_text())["functions"]
keys = {name: secrets.token_urlsafe(32) for name in names}
with os.fdopen(os.open(os.environ["NEXUS_EXPORT_KEYS_FILE"],
                       os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
    json.dump(keys, f)
PY
.venv/bin/python -m flask --app app run --host 127.0.0.1 --port 5080
```

Call `GET /healthz` for readiness. To call a function from another terminal, set `NEXUS_EXPORT_KEYS_FILE` to the private path above. This example calls a function named `quote` that takes one quantity. Choose the arguments from your own manifest.

```python
import json, os, urllib.request
from pathlib import Path

manifest = json.loads(Path("manifest.json").read_text())
key = json.loads(Path(os.environ["NEXUS_EXPORT_KEYS_FILE"]).read_text())["quote"]
request = urllib.request.Request(
    f"http://127.0.0.1:5080/v1/projects/{manifest['project_id']}/functions/quote",
    data=json.dumps({"args": ["3"]}).encode(),
    headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
)
with urllib.request.urlopen(request, timeout=5) as response:
    print(response.headers["Nexus-Definition-Version"], json.load(response))
```

Send exactly one lowercase `args` member with signed decimal integer strings. A successful response contains a decimal result string. A rejected business rule returns HTTP 422 with `function_precondition`. Arithmetic outside the signed 64-bit range returns HTTP 422 with `function_arithmetic`.

## Operate the service

For deployment, load the WSGI application `app:app` in a production WSGI server. Terminate TLS at a trusted ingress and apply traffic limits there. Keep the key file in your secrets store. Restart all WSGI workers when rotating a key, removing a grant or installing a newly generated project. Clients that call multiple functions need the corresponding independent grants. Browser and mobile clients should call an application backend that holds those grants.

The exported code evaluates a bounded arithmetic language. It starts with the manifest and the independent keys you configure. The digest in the manifest identifies the full source definition as reported by NexusCore. Verify any saved schema or delivered artifact through your deployment process. For prices based on a catalog, the calling backend reads the trusted price and supplies it to the function. Order creation, inventory reservations and payments remain application responsibilities. A new export produces a separate directory for review and deployment. The source project's release signatures govern changes installed in NexusCore. Protect and verify the generated deployment artifact through your own release process.
