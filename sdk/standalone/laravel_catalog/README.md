# Standalone Laravel catalog

This application uses the Laravel HTTP kernel to serve the frozen resource. PHP and PDO SQLite with SQLite 3.38+ must be installed. The PHP version and extensions required for this framework release are checked by Composer when installing the bundled lockfile.

## Install the locked dependencies

```sh
composer install --no-dev --prefer-dist --no-interaction
php artisan --version
```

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

From the project root, after installing dependencies and setting the key-file environment variable, run the front controller.

```sh
php -S 127.0.0.1:5080 -t public public/index.php
```

For deployment use PHP-FPM and route incoming requests to `public/index.php`. Forward the Authorization header, preserve the original request URI and query string, and set `NEXUS_CATALOG_KEYS_FILE` in the PHP-FPM pool. Keep debug mode disabled. Limit write access to framework runtime directories and protect the catalog database and manifest as release artifacts. Use TLS and ingress traffic limits. The catalog uses fresh bearer keys and contains a fixed projection of the source data. End-user login, order changes and payments remain separate application services.
