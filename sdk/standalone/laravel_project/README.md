# Run your Laravel project

This release contains the frozen project's resource definitions and named service-role policies. It runs its own SQLite database and accepts independently issued server credentials. New database tables start empty. Keep the generated code and manifest together. The project ID, definition version and definition digest in `manifest.json` identify the source revision.

## Install

Start in the directory containing `artisan` and `manifest.json`. Use 64-bit PHP 8.3 or newer supported by the Composer lock, Composer and PDO SQLite linked to SQLite 3.37 or newer for STRICT tables. The tested system uses Linux and a local filesystem supporting SQLite locks and hard links. Run the commands as the service owner.

```sh
composer install --no-dev --prefer-dist --no-interaction
composer check-platform-reqs --no-dev
php artisan --version
```

## Initialize and grant access

The following Bash commands create a private state directory for this deployment. Save the two absolute paths in your service configuration. All workers and restarts must use the same database and grant file. Run the initialization command once.

```bash
umask 077
state=$(mktemp -d "${TMPDIR:-/tmp}/laravel-project.XXXXXXXX")
export NEXUS_PROJECT_DB="$state/project.sqlite"
export NEXUS_PROJECT_GRANTS_FILE="$state/grants.json"
php bin/init-project.php
```

For a durable deployment, place `state` in persistent storage outside the release and its web root. Each property of the grant file maps one declared role to its fresh bearer. Select only the roles the deployment will use. For the publisher example, create credentials for `east` and `west` with the block below. For another project, substitute its role names. A caller receives its own credential through a private channel. Keep the complete file on the server.

```bash
php -r '
  $m = json_decode(file_get_contents("manifest.json"), true, 512, JSON_THROW_ON_ERROR);
  $grants = [];
  foreach (array_slice($argv, 1) as $role) {
      if (!isset($m["profile"]["policies"][$role])) { exit(1); }
      $grants[$role] = bin2hex(random_bytes(32));
  }
  umask(0077);
  $out = fopen(getenv("NEXUS_PROJECT_GRANTS_FILE"), "xb");
  if (!$out) { exit(1); }
  fwrite($out, json_encode($grants, JSON_THROW_ON_ERROR));
  fclose($out);
' east west
```

## Try the publisher example

Continue in the same shell. This creates one book through the east seller's backend, reads it back, then checks the west seller's list. The service derives the seller column from the authenticated role. The terminal displays the projected book and the empty west list. Set `NEXUS_DEMO_PORT` to a free loopback port if needed. The block stops its temporary server when it finishes.

```bash
(
  set -eu
  port=${NEXUS_DEMO_PORT:-5091}
  origin="http://127.0.0.1:$port"
  project=$(php -r 'echo json_decode(file_get_contents("manifest.json"), true, 512, JSON_THROW_ON_ERROR)["project_id"];')
  books="$origin/v1/projects/$project/data/books"
  php -S "127.0.0.1:$port" -t public public/index.php > "$state/demo-server.log" 2>&1 &
  pid=$!
  trap 'kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true' EXIT
  auth() {
    php -r '
      $g = json_decode(file_get_contents(getenv("NEXUS_PROJECT_GRANTS_FILE")), true, 512, JSON_THROW_ON_ERROR);
      echo "Authorization: Bearer ", $g[$argv[1]], "\n";
    ' "$1"
  }
  for attempt in {1..40}; do
    kill -0 "$pid"
    if auth east | curl --silent --fail --header @- "$books" >/dev/null; then break; fi
    sleep 0.1
  done
  kill -0 "$pid"
  auth east | curl --silent --show-error --fail-with-body --header @- \
    --header 'Content-Type: application/json' --data '{"title":"Example","price":1200,"published":false}' \
    "$books" > "$state/east-created.json"
  id=$(php -r 'echo json_decode(file_get_contents($argv[1]), true, 512, JSON_THROW_ON_ERROR)["id"];' "$state/east-created.json")
  auth east | curl --silent --show-error --fail-with-body --header @- "$books/$id"
  printf '\n'
  auth west | curl --silent --show-error --fail-with-body --header @- "$books"
  printf '\n'
)
```

## Connect another backend

Use the same record path, role bearer and JSON format. POST creates a record, GET lists or reads, PATCH modifies a record and DELETE removes it. Item routes take the record UUID. The service enforces the role's methods, field list and fixed row predicates. On POST the service fills the columns named in the role's match conditions. Writable input fields must be both visible and permitted by the grant. Use `fields` for a projection and `limit` and `offset` for list pagination. Check responses before retrying mutations. This profile provides no durable idempotency receipt for a repeated mutation.

For PHP-FPM, set `public/` as the document root, route to `public/index.php`, forward the HTTP method, URI, body and Authorization header, and explicitly configure both private paths in the pool. Use HTTPS for traffic arriving from outside the host. Back up the database with SQLite's consistent backup facility, retain the matching release and current grant mapping, and test restoration on a separate path before switching writers. Run `php bin/init-project.php` only when provisioning a new empty database. Moving existing records or upgrading this CRUD database to a different definition needs its own data migration.
