# Export a scoped catalog to Flask, PHP or Laravel

Use this target to serve a fixed set of records through a standalone read-only API. A bookstore can export published books for a public-facing backend and separate catalogs for its sellers. Each exported scope contains the rows and columns that its credential can read at capture time. Choose Flask, standalone PHP or Laravel for the generated service. All three read the same authorized SQLite data format.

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

## Choose the target

The default target is Flask. Supply `--target php` to generate a standalone PHP front controller with PDO SQLite, or `--target laravel` to generate a Laravel application with an Artisan entry point, framework route, controller and Composer lockfile. Each target writes a new directory. All consume the same native snapshot under the supplied scope credentials.

| What the exported application can run after the source shuts down | Flask | Plain PHP | Laravel |
|---|---|---|---|
| List and fetch records with the captured row and field grants | Yes | Yes | Yes |
| Run selected bounded pricing formulas | Separate function exporter | Pending | Pending |
| Reserve inventory and persist an idempotent receipt | Pending | Pending | Separate reservation exporter |
| Register accounts, manage a full order lifecycle or capture payments | Pending | Pending | Pending |

```sh
python3 sdk/standalone/export_catalog.py --target laravel --url "$NEXUS_URL" \
  --project-id "$NEXUS_PROJECT_ID" --resource books --sources-file ./catalog-sources.json --out ./laravel-books
cd laravel-books
composer install --no-dev --prefer-dist --no-interaction
php artisan --version
```

PHP 8.2+ with PDO SQLite and SQLite 3.38+ runs the plain PHP target. The Laravel target also requires PHP 8.3+ and the extensions selected by the locked framework dependencies. Set the document root to the generated `public/` directory, forward the request URI and Authorization header, and keep the private snapshot and runtime key file accessible only to the operator and service account. The generated README contains commands to create keys and launch a loopback instance.

## Start and refresh

Follow the README in `book-catalog` to generate independent bearer keys, install the target’s dependencies and run the service. A GET on `/v1/projects/{id}/data/books` lists rows, and a GET with `/{uuid}` retrieves one readable book. Use `fields` to request columns and `limit`, `offset` and `sort=id` or `sort=-id` to page through the data. The operator can stop the source installation after export.

The database contains the union of the selected scopes' visible data. Distribute the service endpoint to clients. Restrict filesystem access to the operator and service account. To withdraw someone's access, remove their alias from the runtime key file and atomically replace that file within the same private directory. PHP and Laravel enforce the replacement on the next request. Flask workers load the file at startup and require a restart. Source revocation takes effect for subsequent captures. For new records, price edits and permission changes, generate a fresh directory and redeploy it.

### Serve PHP or Laravel with PHP-FPM

Give the pool a dedicated service account and an absolute key-file path. With the pool's default environment filtering, set `env[NEXUS_CATALOG_KEYS_FILE] = /srv/private/catalog-keys.json` in the pool configuration. Make the file readable by the pool account with mode 0600. Allow the web server to connect to the pool's Unix socket. Set the server's document root to the release's `public/` directory. For example, this Nginx location sends requests to a fixed front controller and forwards the caller's bearer credential.

```nginx
location / {
    fastcgi_param SCRIPT_FILENAME $document_root/index.php;
    fastcgi_param SCRIPT_NAME /index.php;
    fastcgi_param DOCUMENT_ROOT $document_root;
    fastcgi_param REQUEST_URI $request_uri;
    fastcgi_param QUERY_STRING $query_string;
    fastcgi_param REQUEST_METHOD $request_method;
    fastcgi_param CONTENT_TYPE $content_type;
    fastcgi_param CONTENT_LENGTH $content_length;
    fastcgi_param HTTP_AUTHORIZATION $http_authorization;
    fastcgi_param HTTP_ACCEPT $http_accept;
    fastcgi_param HTTP_HOST $http_host;
    fastcgi_param REMOTE_ADDR $remote_addr;
    fastcgi_param SERVER_NAME $server_name;
    fastcgi_param SERVER_PORT $server_port;
    fastcgi_param SERVER_PROTOCOL $server_protocol;
    fastcgi_param REDIRECT_STATUS 200;
    fastcgi_pass unix:/run/php/catalog.sock;
}
```

The operator owns the manifest and SQLite snapshot. Give the Laravel pool write access to `storage/` and `bootstrap/cache/`. Enable OPcache in the PHP-FPM configuration. For Laravel, run `php artisan optimize` in the release directory after installing its locked dependencies and configuring it. The measured two-worker setup served 793 verified catalog reads/s with both caches enabled at 2,000 offered/s. Run `php artisan optimize:clear` in that directory when replacing cached framework configuration. A health check on `/healthz` opens SQLite and checks its schema. An authorized data request also verifies the full file against the manifest's SHA-256 digest. Use a scoped read to check release integrity after switching releases. The cost of this check grows with the size of the catalog.

## Discover the source API

Read `GET /v1/guides/standalone-catalog` or call the MCP `guide` tool with `{"topic":"standalone-catalog"}`. The frozen project's scoped OpenAPI lists `GET /v1/projects/{id}/catalog/{resource}/snapshot` for eligible grants. The snapshot contains its chosen fields, sorted rows, source project, resource, definition version and digest. The limit is 2,000 rows and 8 MiB per scope. For exact numeric values the Python SDK's `catalog_snapshot(resource)` and TypeScript SDK's `catalogSnapshot(resource)` return the original JSON bytes.

This export serves a static catalog. A separate Laravel exporter supports an independent stock reservation ledger. A live storefront also needs its account lifecycle, order handling and payment integration. [Laravel reservation export](standalone-inventory.md)

[Generated project's README](../sdk/standalone/catalog/README.md) · [Standalone pricing functions](standalone-flask.md)

The Flask target shares a bounded in-process cache for repeated reads of small immutable pages. Every request still authenticates and validates the selected fields. Entries are scoped to the same catalog, grant, record or list, fields and pagination. A worker retains up to 64 successful response bodies of at most 32 KiB each. Restarting the worker reloads its keys and database and clears its cached pages.

[PHP project instructions](../sdk/standalone/php_catalog/README.md) · [Laravel project instructions](../sdk/standalone/laravel_catalog/README.md)
