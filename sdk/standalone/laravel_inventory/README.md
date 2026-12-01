# Standalone Laravel inventory reservations

This service executes the frozen operation named in `manifest.json`. It decrements one scoped item's available stock, records the reservation and saves a durable receipt in one SQLite transaction. It runs independently of NexusCore. The release contains opening inventory in `seed.sqlite`. Subsequent reservations live in a separate database.

## Install and initialize

Use 64-bit PHP 8.3 or later supported by the lock, Composer, and PDO SQLite on a local filesystem that supports file locking and hard links. Start in this release directory. Keep the release and private state on the server.

When `handoff.json` is present, it records the source project's active write fence generation and unique fence ID, definition revision, dataset ID and seed checksum. Each seller's opening balance was captured under that same fence. Before enabling purchases, use the source editor's credential to read `GET /v1/projects/{id}/write-fence`. Confirm the same active generation, fence ID and revision on the authoritative source. Keep the source fenced while this service owns writes. A source restore or a change of authority requires reconciliation before switching traffic. For a manual export, the operator must drain and stop all source stock writers before capture and keep them stopped through cutover.

Resolve uncertain native purchases by retrying the original request, with the same principal and idempotency key, on the source that first received it. The source retains its reservations and retry history. Point all destination workers at one live database when enabling new purchases.

```sh
composer install --no-dev --prefer-dist --no-interaction
composer check-platform-reqs --no-dev
php artisan --version
state_dir="${PWD}-state"
mkdir -m 700 "$state_dir"
export NEXUS_INVENTORY_DB="$state_dir/live.sqlite"
export NEXUS_INVENTORY_KEYS_FILE="$state_dir/grants.json"
php bin/init-inventory.php
```

Initialize once. The command checks the seed and its relationships and requires a new destination. If interrupted while publishing the initial seed, rerun the command with the same paths. It finishes an identifiable pending seed publication and refuses to replace a live ledger. A restart must reuse the same database. A fresh export has its own dataset identifier. Use the migration command below to attach a compatible release to your existing live ledger. To back up the live database, use SQLite's online backup facility or stop writers and use a consistent offline copy. Restore the matching release and current grants alongside it.

## Upgrade an existing inventory service

Use Linux and Python 3.11 or newer with the standard SQLite module and its deserialize support on the database host. Keep both trusted release directories with their original manifests, seeds and any handoff receipts. Install the target's locked Composer dependencies first. Keep the same absolute database path, grant file and stable principal aliases. Each release must represent the same project, reservation contract, seller scopes, item IDs and original opening balances. The target must carry a fresh dataset ID. The migrator checks that each receipt agrees with its reservation and that the live units reconcile with all sales.

| How the two verified release archives were captured | What the operator supplies |
|---|---|
| Both exports share a native write fence | Keep both original handoff receipts. The generation, fence ID and frozen revision must match. |
| A signed native update advanced the fence while writes stayed paused | Keep the predecessor release and the target’s version 2 handoff receipt. To generate the target, use the exporter’s `--previous-handoff` option with the predecessor’s receipt and the exact new fence generation and ID. The target receipt identifies the old and new acquisitions, both definition digests and the signed release digest. Apply each transition in order. |
| Both releases were captured under a manually enforced write drain | Confirm all native stock writers were stopped at each capture and remain stopped. Add `--allow-manual-source` to every plan, apply and retry command. The flag records the operator’s choice for these invocations. Manual exports may move to a newer compatible definition. |

The exporter reads the continuity record from the native editor API. Verify both archives against checksums from your trusted delivery channel before running the local command. A release from another branch, a skipped guarded revision or a mixture of manual and guarded captures is refused.

Run these commands from the **target** release. Supply the old release's canonical directory, the existing 0600 database and a new rollback filename in a private 0700 directory outside both releases.

```sh
old_release=/srv/bookstore/releases/previous
export NEXUS_INVENTORY_DB=/srv/bookstore/state/live.sqlite
rollback=/srv/bookstore/state/pre-upgrade.sqlite
python3 bin/migrate-inventory.py --from-release "$old_release" --database "$NEXUS_INVENTORY_DB" --backup "$rollback" --plan
python3 bin/migrate-inventory.py --from-release "$old_release" --database "$NEXUS_INVENTORY_DB" --backup "$rollback"
```

A plan reports the source, target and ledger counts. Schedule a brief checkout pause for apply. Applying the change waits for admitted SQLite writes, saves a private 0400 rollback snapshot, and commits the new dataset identity and receipt layout in the original database. Keep that same database on all target workers. Route purchases to the target after its `GET /healthz` succeeds, then replay one known purchase with its original principal and idempotency key. The original receipt should return. Requests using the retired release's dataset receive `503 inventory_unavailable` after cutover.

If the command is interrupted, retry it from the same release with the same arguments. A committed migration returns `already_applied` after verifying its retained backup. A busy ledger can be retried. If a rollback snapshot was published before an interrupted commit and more sales occurred on the original service, keep the snapshot and use a new backup filename. To restore an earlier state, first stop writers, reconcile all later sales and receipts, and restore the snapshot to a fresh private 0600 database with its matching release and current grants. Keep a single writable ledger for the stock.

## Issue one service grant

Each stable principal alias represents a calling backend and is bound to one exported seller scope. Keep separate aliases for independently accountable callers. Never reassign a previous caller's alias to another customer. The following creates an owner-only file for a demonstration principal using the first scope in the manifest. Choose the intended scope explicitly for a real deployment.

```sh
php -r '
    $m=json_decode(file_get_contents("manifest.json"),true,512,JSON_THROW_ON_ERROR);
    $grant=["checkout_demo"=>["scope"=>$m["scopes"][0],"token"=>bin2hex(random_bytes(32))]];
    umask(0077);
    $out=fopen(getenv("NEXUS_INVENTORY_KEYS_FILE"),"x");
    if (!$out) { exit(1); }
    fwrite($out,json_encode($grant,JSON_THROW_ON_ERROR));
    fclose($out);
'
php artisan optimize
php -S 127.0.0.1:5081 -t public public/index.php
```

Rotate a token for the same principal and scope by atomically replacing the entire private grant file. To withdraw access remove that alias. Keep credentials on the calling backend. The scope controls which captured item IDs the caller can reserve. Grant configuration and current stock are checked by the server.

## Call the operation

Send a JSON object with exactly the two inputs in the manifest. Pass the item UUID and a positive integer that fits in a signed 64-bit value. On success the response maps the two source step names to the stock item's UUID and the newly created reservation UUID. Save a distinct `Idempotency-Key` for each purchase attempt. After a timeout send the same key, principal, item and quantity. The server returns the original reservation, including when no stock remains. Changing a purchase's inputs while reusing its key produces a conflict.

For the example `reserve_book` workflow, export `ITEM_ID` in the calling terminal as a book UUID from the authorized seller's catalog. To try the bundled sample without its source, the operator can select a test UUID for the demonstration grant from the local opening seed.

```sh
export NEXUS_INVENTORY_KEYS_FILE="${PWD}-state/grants.json"
export ITEM_ID=$(php -r '
    $grants=json_decode(file_get_contents(getenv("NEXUS_INVENTORY_KEYS_FILE")),true,512,JSON_THROW_ON_ERROR);
    $db=new PDO("sqlite:".__DIR__."/seed.sqlite",null,null,[PDO::SQLITE_ATTR_OPEN_FLAGS=>PDO::SQLITE_OPEN_READONLY]);
    $row=$db->prepare("SELECT id FROM inventory WHERE scope=? AND units>0 ORDER BY id LIMIT 1");
    $row->execute([$grants["checkout_demo"]["scope"]]);
    echo $row->fetchColumn();
')
```

Run the following in another terminal from the release directory with the same private key-file path and an item that has stock.

```sh
export NEXUS_INVENTORY_KEYS_FILE="${PWD}-state/grants.json"
route=$(php -r '$m=json_decode(file_get_contents("manifest.json"),true); echo "/v1/projects/".$m["project_id"]."/operations/".$m["operation"];')
body=$(php -r '$m=json_decode(file_get_contents("manifest.json"),true); echo json_encode([$m["item_input"]=>getenv("ITEM_ID"),$m["quantity_input"]=>1],JSON_THROW_ON_ERROR);')
php -r '$g=json_decode(file_get_contents(getenv("NEXUS_INVENTORY_KEYS_FILE")),true); echo "Authorization: Bearer ".$g["checkout_demo"]["token"]."\n";' | \
  curl --silent --show-error --fail-with-body --header @- --header 'Content-Type: application/json' \
    --header 'Idempotency-Key: checkout-attempt-001' --data "$body" "http://127.0.0.1:5081$route"
```

For a deployment, serve only `public/` through PHP-FPM with TLS at ingress. Forward the original request URI, request body, HTTP method, `Authorization` and `Idempotency-Key`. Set both absolute paths in the FPM pool with `env[NEXUS_INVENTORY_DB]` and `env[NEXUS_INVENTORY_KEYS_FILE]`. The worker needs read access to the generated files and grants, and write access to the state directory, `storage/` and `bootstrap/cache/`. Keep credentials, live SQLite files and the release seed outside the document root. Check `GET /healthz` after startup.
