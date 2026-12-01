# Export a reservation workflow to Laravel

A generated Laravel application can reserve stock after NexusCore and its PostgreSQL database stop. The compiler takes its operation name, two input names, both source step names, stock resource and quantity column from the frozen definition. The generated service maintains its own SQLite stock, reservations and idempotency receipts. The catalog exporter remains available for read-only data.

## Define the source

The example defines a bookstore with two seller scopes. Apply it through the project schema plan and apply APIs in development, then freeze it. Populate the stock rows and issue one named GET credential per seller scope. Read the source guide with `GET /v1/guides/standalone-inventory` or call the MCP `guide` tool with `{"topic":"standalone-inventory"}`.

[Complete source definition](../sdk/standalone/examples/inventory-reservation.json) · [Project workflows](workflows.md)

The supported definition has two resources and one operation. Its first step decrements a required integer stock field on the item named by a UUID input. Its second step inserts the resulting item's UUID reference and the same positive integer quantity into a reservation. Each source read policy exposes the stock field and selects a seller using a fixed text or UUID condition. Supply source keys that return disjoint item sets. Unsupported definitions fail before a release directory is published. Existing accounts, prior orders, payments, extra operations and source idempotency history are outside this target.

## Hand over the stock

1. Freeze the installed definition and choose which callers will switch to Laravel. Keep their unresolved native requests and idempotency keys so the source can return their original receipts.
2. Store one read credential per seller in a mode-0600 file and set the private source editor credential in `NEXUS_PROJECT_KEY`. Use HTTPS or a loopback origin.
3. Run the exporter with `--acquire-fence`. A successful acquisition waits for existing native record transactions and pauses further changes to this project's records and definition. Other projects can keep accepting writes. The exporter checks the acquisition inside each scoped data read and publishes the finished directory atomically.
4. Keep the source fenced. Match the active generation, acquisition ID and definition to the exported `handoff.json`. Install the locked Laravel dependencies, initialize **one** private database and route new orders there. Resolve an uncertain native purchase with its original native principal and key before retrying that intent at the destination.

```sh
python3 - <<'PY'
import json, os
keys = {"east": os.environ["EAST_SOURCE_KEY"], "west": os.environ["WEST_SOURCE_KEY"]}
with os.fdopen(os.open("inventory-scopes.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
    json.dump(keys, out)
PY
python3 sdk/standalone/export_inventory.py --url "$NEXUS_URL" --project-id "$NEXUS_PROJECT_ID" \
  --acquire-fence --workflow reserve_book --sources-file ./inventory-scopes.json --out ./book-reservations
cd book-reservations
```

### Resume an interrupted export

Read `GET /v1/projects/{id}/write-fence` with the project editor, or call the read-only MCP tool `write_fence`. If a request timed out, check whether the source committed it. Verify the generation and the 32-character `fence_id` against the handoff you intend to resume. Repeat the export command with `--fence-generation "$GENERATION" --fence-id "$FENCE_ID"` in place of `--acquire-fence`. Use a fresh output directory. Failed exports leave any committed hold active. If the destination already exists, inspect its `handoff.json` before attempting another export.

To cancel **before the target has accepted purchases**, send an editor-authorized `PUT /v1/projects/{id}/write-fence` with `active: false`, the current `expected_generation`, installed `definition_version`, `definition_digest` and the exact active `fence_id`. A stale request returns `409 fence_conflict`. An acquisition without a timely lock returns `503 fence_busy`. Read the current state before deciding whether to retry. Once Laravel has accepted a sale, reopening NexusCore requires reconciling the destination ledger and retiring the other writer.

The fence covers native application records and their definition across replicas. Identity, private files, payments and external jobs retain their own lifecycles. While held, a fresh native record write returns `409 project_write_fenced` on an updated API. Authorized reads and replays of already committed purchases stay available. The flagless export continues to support installations where the operator independently drains and keeps writers stopped.

Keep a current copy of `handoff.json` outside source backups. It binds this source acquisition to the dataset and seed hash. The file uses operator-controlled provenance. Separately authenticated project credentials authorize the capture and any subsequent control action. [Source recovery instructions](backup.md#restore-a-source-after-an-inventory-handoff)

The generated README includes copyable startup and request examples. Each fresh grant binds a stable principal to one captured seller scope. A bearer, a valid idempotency key and both declared inputs are required on `POST /v1/projects/{id}/operations/{name}`. An operator can rotate a bearer without losing that principal's purchase history. The service checks a queued caller's grant again when it obtains the SQLite write lock. For a hard operational cutoff, stop admitting requests and drain active transactions before changing authority.

[Generated application instructions](../sdk/standalone/laravel_inventory/README.md)

## Interpret a response

| HTTP result | Caller action |
|---|---|
| 200 with `steps` | Keep the reservation UUID. Replaying the same intent with the same principal and key returns that UUID. |
| 400 or 413 | Correct the input names, types, key, or body size. |
| 401 or 403 | Check the caller's current grant, scope, project and operation. |
| 409 `condition_failed` | The requested stock is unavailable within this grant. |
| 409 `idempotency_conflict` | Reconcile the original intent. Reusing that key with a different input or scope conflicts with its receipt. |
| 503 or an interrupted reply | Restore availability, then retry the original input and key. The transaction stores stock, reservation and receipt together. |

A key is one to 128 ASCII letters, digits, dots, underscores, tildes or hyphens. The server accepts a JSON object up to 8,192 bytes. For PHP-FPM forward both `HTTP_AUTHORIZATION` and `HTTP_IDEMPOTENCY_KEY`, including `fastcgi_param HTTP_IDEMPOTENCY_KEY $http_idempotency_key;`. Forward the original method and URI, route to `public/index.php`, and configure the two private paths explicitly in the FPM pool. The DB's canonical absolute path must be in an existing 0700 directory outside the release.

## Recover an acknowledged reservation

Take a consistent SQLite online backup of the live database and retain the matching release and current grant mapping. A successful transaction's receipt is in the same backup snapshot as the change to its stock. For restore, drain the old writers. Restore to a new private file, verify SQLite integrity and foreign keys, set the new absolute database path and check `/healthz`. Replay a known acknowledged reservation and verify its original UUID. Retire the old writer before admitting live traffic.

The seed is opening inventory. A backup taken before a later sale also predates that sale's receipt. Reconcile the missing interval with a trusted transaction record before reopening purchases. A fresh export carries a new dataset identifier. Replacing a deployed release with one bound to a different dataset requires an explicit ledger migration.
