# Standalone PHP catalog

This project serves the captured records through PHP and PDO SQLite. Use PHP 8.2+ and SQLite 3.38+ on Linux. The generated project runs after the source NexusCore and PostgreSQL stop.

## Configure the catalog keys

Open `manifest.json` to find the project ID, resource name and available scope aliases. The SQLite database contains every included scope's projected records. Keep the entire project on the server. Point the web server's document root at the `public/` subdirectory.

Create fresh operator-owned keys in a separate private directory. From the project root, run the following with a PHP CLI account that can read the manifest.

```sh
export NEXUS_CATALOG_KEYS_FILE="$(pwd)/../catalog-runtime-keys.json"
php -r '
    $manifest = json_decode(file_get_contents("manifest.json"), true, 512, JSON_THROW_ON_ERROR);
    $keys = [];
    foreach (array_keys($manifest["scopes"]) as $alias) {
        $keys[$alias] = bin2hex(random_bytes(32));
    }
    umask(0077);
    $file = fopen(getenv("NEXUS_CATALOG_KEYS_FILE"), "x");
    if (!$file) { exit(1); }
    fwrite($file, json_encode($keys, JSON_THROW_ON_ERROR));
    fclose($file);
'
```

Provide each calling backend only the credential for its own scope. To read a page, send a bearer-authenticated `GET /v1/projects/{project_id}/data/{resource}?limit=2&offset=0`. For one row, append its UUID to the resource path. The supported list parameters are `fields`, `limit`, `offset` and `sort=id` or `sort=-id`. Item reads accept `fields`. Read `Nexus-Definition-Version` on a successful response.

For example, with a scope named `catalog`, run the following from a second terminal in the project directory. Set the absolute path of the same key file in that terminal.

```sh
resource_path=$(php -r '$m=json_decode(file_get_contents("manifest.json"),true); echo "/v1/projects/".$m["project_id"]."/data/".$m["resource"];')
php -r '$k=json_decode(file_get_contents(getenv("NEXUS_CATALOG_KEYS_FILE")),true); echo "Authorization: Bearer ".$k["catalog"]."\n";' | \
  curl --silent --show-error --fail --header @- "http://127.0.0.1:5080$resource_path?limit=2"
```

The source policy and records are fixed at export time. To withdraw a standalone grant, atomically replace the key file in its private directory. To deliver a new data snapshot, export a new directory and switch the deployment to that release. Protect the manifest and SQLite file together in your artifact distribution process.

## Start locally

After creating the key file, start the service from the project root.

```sh
php -S 127.0.0.1:5080 -t public public/index.php
```

Check `GET /healthz` and exercise a scoped data request. For production use PHP-FPM behind a TLS web server. Forward application routes to `public/index.php`, preserve the original query and Authorization header, and provide the absolute key-file path to the PHP-FPM pool in `NEXUS_CATALOG_KEYS_FILE`. Give the worker read access to the release and key file. Apply traffic limits at your ingress.
