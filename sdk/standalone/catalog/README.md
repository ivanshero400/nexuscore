# Run the exported read-only catalog

This Flask application serves the rows and fields captured for each scope at export time. Open `manifest.json` for the project ID, resource name, source definition revision, scope aliases and permitted columns. `catalog.sqlite` contains the data for all exported scopes. Treat both files as operator data.

## Start on Linux

Install Python 3.11 or newer. From the directory containing `app.py`, run:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
export NEXUS_CATALOG_KEYS_FILE="$(pwd)/../catalog-keys.json"
.venv/bin/python - <<'PY'
import json, os, secrets
from pathlib import Path

scopes = json.loads(Path("manifest.json").read_text())["scopes"]
keys = {alias: secrets.token_urlsafe(32) for alias in scopes}
fd = os.open(os.environ["NEXUS_CATALOG_KEYS_FILE"], os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
with os.fdopen(fd, "w") as output:
    json.dump(keys, output)
PY
.venv/bin/python -m flask --app app run --host 127.0.0.1 --port 5080
```

Give the calling backend the key for its own scope. A scope named `catalog` can represent published listings if its source policy selected those books. Scope names are chosen during export.

From the generated directory in a second terminal, set `NEXUS_CATALOG_KEYS_FILE` to the absolute path of the same private file. The following example requests up to two authorized rows. Replace `catalog` with a scope in your manifest.

```python
import json, os, urllib.request
from pathlib import Path

manifest = json.loads(Path("manifest.json").read_text())
token = json.loads(Path(os.environ["NEXUS_CATALOG_KEYS_FILE"]).read_text())["catalog"]
base = f"http://127.0.0.1:5080/v1/projects/{manifest['project_id']}/data/{manifest['resource']}"
request = urllib.request.Request(base + "?limit=2&offset=0", headers={"Authorization": "Bearer " + token})
with urllib.request.urlopen(request, timeout=5) as response:
    print(json.load(response))
```

Use `GET /healthz` to check readiness. List rows using `fields`, `limit`, `offset` and `sort=id` or `sort=-id`. The list defaults to 50 rows and accepts up to 200 per request. Append a row UUID to the data URL for an individual record, optionally selecting its fields. A missing row and a row outside the caller's scope both return 404.

## Operate the service

Use a production WSGI server loading `app:app` in each worker, with TLS and traffic limits at the ingress. Install the generated directory on read-only storage. The service verifies the SQLite digest against the manifest at startup. Protect both files through your deployment process. Distributing the directory grants the recipient access to the complete exported dataset.

Data, permissions and session revocation on the source can change after capture. Remove or rotate the matching standalone key and restart all workers to withdraw access here. To refresh data or policies, export a new directory, verify it, and switch all workers to it. A scope always reads its own captured data. Different scopes can be captured at different instants on the same source revision.
