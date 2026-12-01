# Export a scoped catalog to Flask

Use this target to serve a fixed set of records through a standalone read-only API. A bookstore can export published books for a public-facing backend and separate catalogs for its sellers. Each exported scope contains the rows and columns that its credential can read at capture time. The generated project runs on Python, Flask and SQLite.

## Choose the source credentials

Freeze the source project. For the public catalog, issue a named role with GET permission on the resource, a field list and the required publication condition. For a seller, use an authenticated end-user session in an `assigned_role` project whose resource declares an `owner_field`. The native policy engine checks both the assigned role and the user's row ownership. A named service role with a fixed seller condition is another option. One resource and one to eight scopes fit in an export.

Create an operator-owned file with mode 0600. Map each scope alias to its own source credential. The following example reads three tokens already supplied in your private environment and creates the file exclusively.

```sh
python3 - <<'PY'
import json, os
keys = {alias: os.environ[variable] for alias, variable in [
    ("catalog", "CATALOG_SOURCE_TOKEN"),
    ("seller_a", "SELLER_A_SESSION"),
    ("seller_b", "SELLER_B_SESSION"),
]}
fd = os.open("catalog-sources.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(keys, f)
PY
python3 sdk/standalone/export_catalog.py --url "$NEXUS_URL" --project-id "$NEXUS_PROJECT_ID" \
  --resource books --sources-file ./catalog-sources.json --out ./book-catalog
```

Use HTTPS or a loopback HTTP origin. The exporter checks each credential against the live project, requires matching definition versions and digests, and writes the result to a new directory. Each scope uses one consistent database read. Two scopes may observe different record values if the application changes them between captures. A limit violation aborts the export, so the caller can spot an incomplete catalog before distribution.

## Start and refresh

Follow the README in `book-catalog` to generate independent bearer keys, install Flask and run the service. A GET on `/v1/projects/{id}/data/books` lists rows, and a GET with `/{uuid}` retrieves one readable book. Use `fields` to request columns and `limit`, `offset` and `sort=id` or `sort=-id` to page through the data. The operator can stop the source installation after export.

The database contains the union of the selected scopes' visible data. Distribute the service endpoint to clients. Restrict filesystem access to the operator and deployment process. To withdraw someone's access from the independent service, remove the corresponding standalone key and restart its workers. Source revocation takes effect for subsequent captures. For new records, price edits and permission changes, generate a fresh directory and redeploy it.

## Discover the source API

Read `GET /v1/guides/standalone-catalog` or call the MCP `guide` tool with `{"topic":"standalone-catalog"}`. The frozen project's scoped OpenAPI lists `GET /v1/projects/{id}/catalog/{resource}/snapshot` for eligible grants. The snapshot contains its chosen fields, sorted rows, source project, resource, definition version and digest. The limit is 2,000 rows and 8 MiB per scope. For exact numeric values the Python SDK's `catalog_snapshot(resource)` and TypeScript SDK's `catalogSnapshot(resource)` return the original JSON bytes.

This export serves a static catalog. A live storefront still needs its account lifecycle, writes, inventory transactions, order handling and payment integration.

[Generated project's README](../sdk/standalone/catalog/README.md) · [Standalone pricing functions](standalone-flask.md)

Repeated reads of small immutable pages share a bounded in-process cache. Every request still authenticates and validates the selected fields. Entries are scoped to the same catalog, grant, record or list, fields and pagination. A worker retains up to 64 successful response bodies of at most 32 KiB each. Restarting the worker reloads its keys and database and clears its cached pages.
