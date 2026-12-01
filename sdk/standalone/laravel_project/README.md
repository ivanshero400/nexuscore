# Run your Laravel project

This release contains the frozen project's resource definitions and named service-role policies. It runs its own SQLite database and accepts independently issued server credentials. New database tables start empty. Keep the generated code and manifest together. The project ID, definition version and definition digest in `manifest.json` identify the source revision.

## Install

Start in the directory containing `artisan` and `manifest.json`. The HTTP walkthrough uses curl 7.82+ and Bash. Use 64-bit PHP 8.3 or newer supported by the Composer lock, Composer and PDO SQLite linked to SQLite 3.37 or newer for STRICT tables. The tested system uses Linux and a local filesystem supporting SQLite locks and hard links. Run the commands as the service owner.

```sh
composer install --no-dev --prefer-dist --no-interaction
composer check-platform-reqs --no-dev
php artisan --version
```

## Initialize and grant access

The following Bash commands create a private state directory for this deployment. Save the two absolute paths in your service configuration. All workers and restarts must use the same database and grant file. Run the initialization command once. Select the walkthrough for your exported definition in this shell. For `publisher-relations.json`, run `export NEXUS_DEMO_RELATIONS=1`. For `publisher-joins.json`, run `export NEXUS_DEMO_RELATIONS=joins`. Leave the variable unset for the basic `publisher-project.json` example.

```bash
umask 077
state=$(mktemp -d "${TMPDIR:-/tmp}/laravel-project.XXXXXXXX")
export NEXUS_PROJECT_DB="$state/project.sqlite"
export NEXUS_PROJECT_GRANTS_FILE="$state/grants.json"
php bin/init-project.php
```

For a durable deployment, place `state` in persistent storage outside the release and its web root. Each property of the grant file maps one declared role to its fresh bearer. Select only the roles the deployment will use. The example creates credentials for sellers `east` and `west`. Relations mode also issues a separate `catalog` service credential to manage shared publishers. For another project, substitute its role names. A caller receives its own credential through a private channel. Keep the complete file on the server.

```bash
roles=(east west)
if [[ ${NEXUS_DEMO_RELATIONS:-0} == 1 || ${NEXUS_DEMO_RELATIONS:-0} == joins ]]; then roles+=(catalog); fi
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
' "${roles[@]}"
```

## Try the publisher example

The basic fixture creates a book with a price and a publication flag. Both relation examples create a publisher and link a book to its ID. The relations walkthrough checks that deleting a referenced publisher returns HTTP 409 with `constraint_conflict`. The joins walkthrough reads the book with its publisher under the east seller’s grant.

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
  request() {
    local role=$1
    shift
    auth "$role" | curl --silent --show-error --header @- "$@"
  }
  record_id() {
    php -r 'echo json_decode(file_get_contents($argv[1]), true, 512, JSON_THROW_ON_ERROR)["id"];' "$1"
  }
  body='{"title":"Example","price":1200,"published":false}'
  if [[ ${NEXUS_DEMO_RELATIONS:-0} == 1 || ${NEXUS_DEMO_RELATIONS:-0} == joins ]]; then
    publishers="$origin/v1/projects/$project/data/publishers"
    publisher_body='{"name":"Harbor Press"}'
    if [[ $NEXUS_DEMO_RELATIONS == joins ]]; then publisher_body='{"name":"Harbor Press","listed":true}'; fi
    request catalog --fail-with-body --json "$publisher_body" "$publishers" > "$state/publisher.json"
    publisher=$(record_id "$state/publisher.json")
    body=$(php -r 'echo json_encode(["title"=>"Coastal Atlas","publisher_id"=>$argv[1]], JSON_THROW_ON_ERROR);' "$publisher")
  fi
  request east --fail-with-body --json "$body" "$books" > "$state/east-created.json"
  id=$(record_id "$state/east-created.json")
  if [[ ${NEXUS_DEMO_RELATIONS:-0} == 1 ]]; then
    status=$(request catalog --request DELETE --output "$state/delete.json" --write-out '%{http_code}' "$publishers/$publisher")
    [[ $status == 409 ]]
    php -r 'exit(json_decode(file_get_contents($argv[1]), true, 512, JSON_THROW_ON_ERROR)["error"]["code"] === "constraint_conflict" ? 0 : 1);' "$state/delete.json"
  elif [[ ${NEXUS_DEMO_RELATIONS:-0} == joins ]]; then
    request east --fail-with-body --json '{"resource":"books","fields":["title"],"include":[{"via":"publisher_id","fields":["name"]}]}' "$origin/v1/projects/$project/query" > "$state/join.json"
    php -r '
      $page = json_decode(file_get_contents($argv[1]), true, 512, JSON_THROW_ON_ERROR);
      $row = $page["items"][0];
      if ($row["data"]["title"] !== "Coastal Atlas" || $row["related"]["publisher_id"] !== ["name" => "Harbor Press"]) { exit(1); }
      echo json_encode($row, JSON_THROW_ON_ERROR), "\n";
    ' "$state/join.json"
  fi
  request east --fail-with-body "$books/$id"
  printf '\n'
  west=$(request west --fail-with-body "$books")
  [[ $west == '[]' ]]
  printf '%s\n' "$west"
)
```

## Use a foreign key

Inspect the fields under `profile.resources` in `manifest.json`. A field with `type: uuid` and `references` holds a record ID in the named resource. Supply an existing parent ID when creating a child with a required reference. An optional reference may be omitted or set to JSON `null`. PATCH can replace either reference with another existing ID or clear an optional one. Deleting a parent still in use returns HTTP 409. Change or remove the referencing records first.

With the `publisher-relations.json` fixture, relations mode includes the `catalog` grant. Using the `catalog` token, POST `{"name":"Harbor Press"}` to `/v1/projects/{id}/data/publishers`. Using the `east` token, POST `{"title":"Coastal Atlas","publisher_id":"<returned UUID>"}` to the books collection. Omit the optional distributor or clear it later with PATCH and `{"distributor_id":null}`. To read the name, use the publisher record route with that UUID and `?fields=name`. This fixture explicitly grants sellers that read on the shared publisher table.

A role's permission to read a child reference exposes the parent ID. Reading parent fields takes a separate grant on the parent row. The reference constraint checks existence. It allows a client that can write the child to link a known parent ID independently of the parent's visibility. An application that requires both records to have the same seller needs a separate ownership check. The export profile supports direct record operations and one-hop reads over declared references. Bare UUID fields, fixed UUID row predicates and live upgrades of this database are outside its scope.

## Read a book and its publisher in one request

After running the related-publisher walkthrough, send this JSON with the `east` token to `POST /v1/projects/{id}/query` as `application/json` while the service is running.

```json
{
  "resource": "books",
  "fields": ["title"],
  "include": [{"via": "publisher_id", "fields": ["name"]}],
  "limit": 25
}
```

The sample result contains `data.title` and `related.publisher_id.name` within each item. GET permission is required on both resources. A role missing the parent GET grant receives HTTP 403. If a readable parent is hidden by its row rule or by the include's own filter, its entry in `related` is `null` and the visible book remains in the result. The same null is returned for an unset optional reference.

Choose 1–32 readable fields per resource, up to three distinct outgoing references, and at most 16 filters per resource. The query accepts up to 100 base rows per page and defaults to 25. Use `eq` or `ne` on text or null. Integer, Boolean and UUID values also support `lt`, `lte`, `gt` and `gte`. PostgreSQL full-text search, text range comparisons and deeper joins are outside this profile. If the items exceed 8 MiB, reduce the requested fields or page limit after HTTP 413 `query_page_too_large`. When `next_cursor` is present, resend the same body with `cursor` set to that value. Use the same role credential. Cursors expire after 15 minutes, and each request sees the current data and grants.

SQLite initialization creates a private per-installation cursor key. A consistent SQLite backup includes it. Review or rotate recovered grants before allowing traffic.

## Connect another backend

Use the same record path, role bearer and JSON format. POST creates a record, GET lists or reads, PATCH modifies a record and DELETE removes it. Item routes take the record UUID. The service enforces the role's methods, field list and fixed row predicates. On POST the service fills the columns named in the role's match conditions. Writable input fields must be both visible and permitted by the grant. Use `fields` for a projection and `limit` and `offset` for list pagination. Check responses before retrying mutations. This profile provides no durable idempotency receipt for a repeated mutation.

For PHP-FPM, set `public/` as the document root, route to `public/index.php`, forward the HTTP method, URI, body and Authorization header, and explicitly configure both private paths in the pool. Use HTTPS for traffic arriving from outside the host. Back up the database with SQLite's consistent backup facility, retain the matching release and current grant mapping, and test restoration on a separate path before switching writers. Run `php bin/init-project.php` only when provisioning a new empty database. Moving existing records or upgrading this CRUD database to a different definition needs its own data migration.
