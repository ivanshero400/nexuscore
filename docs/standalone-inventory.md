# Export a reservation workflow to Laravel

A generated Laravel application can reserve stock after NexusCore and its PostgreSQL database stop. The compiler takes its operation name, two input names, both source step names, stock resource and quantity column from the frozen definition. The generated service maintains its own SQLite stock, reservations and idempotency receipts. The catalog exporter remains available for read-only data.

## Define the source

The example defines a bookstore with two seller scopes. Apply it through the project schema plan and apply APIs in development, then freeze it. Populate the stock rows and issue one named GET credential per seller scope. Read the source guide with `GET /v1/guides/standalone-inventory` or call the MCP `guide` tool with `{"topic":"standalone-inventory"}`.

[Complete source definition](../sdk/standalone/examples/inventory-reservation.json) · [Project workflows](workflows.md)

The supported definition has two resources and one operation. Its first step decrements a required integer stock field on the item named by a UUID input. Its second step inserts the resulting item's UUID reference and the same positive integer quantity into a reservation. Each source read policy exposes the stock field and selects a seller using a fixed text or UUID condition. Supply source keys that return disjoint item sets. Unsupported definitions fail before a release directory is published. Existing accounts, prior orders, payments, extra operations and source idempotency history are outside this target.

## Hand over the stock

1. Freeze the installed definition and choose which callers will switch to Laravel. Keep their unresolved native requests and idempotency keys so the source can return their original receipts.
2. Store one read credential per seller in a mode-0600 file and set the private source editor credential in `NEXUS_PROJECT_KEY`. Use HTTPS or a loopback origin.
3. Run the exporter with `--acquire-fence`. A successful acquisition waits for existing native record transactions and pauses native record writes and ordinary definition changes for this project. Other projects can keep accepting writes. The exporter checks the acquisition inside each scoped data read and publishes the finished directory atomically.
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

## Upgrade a live Laravel ledger

Use this path for a generated reservation service that has already taken orders. The target release supplies the migration command. The existing ledger supplies the current stock, reservations and retry history. Each untouched seed describes the site's original opening inventory. Keep the native source retired throughout. Verify both release archives against digests obtained through your trusted delivery channel.

| How the two releases were captured | Requirement |
|---|---|
| Both under the same NexusCore write fence | Same project, acquisition ID, generation and frozen definition. Retain both original `handoff.json` files. |
| Source and its immediately following signed acquisition | The target's v2 receipt must link the predecessor and successor. Both captures must have identical item ownership and opening inventory. Follow the signed update procedure below. |
| Both with an independently enforced native write drain | The operator must confirm that the drain held for both captures and remains in force. Add `--allow-manual-source` to plan, apply and retry. A newer definition may include changes that preserve the compiled reservation contract. |
| Mixed modes, changed item ownership, altered opening balances, changed purchase inputs or definition downgrade | The migration refuses the pair. Keep the existing installation serving its ledger. |

Both releases must describe the same operation, inputs, steps, resources, seller scopes and opening inventory with distinct dataset IDs. Use Linux and Python 3.11+ with SQLite deserialization on the operator host. Keep the same current grant mapping and stable caller aliases. Use a filesystem that supports SQLite locking, fsync and atomic no-replace rename. Allow room for a full staged snapshot, the live database's growth and its journal. The command may stage another snapshot to check an earlier interrupted attempt.

From the new release directory, point the command at the previous release, the actual live database and a fresh backup filename. The database must be a private 0600 regular file. Keep it and the backup outside both release trees in directories with mode 0700.

```bash
upgrade=(python3 bin/migrate-inventory.py --from-release "/srv/books/previous"
         --database "/srv/books/state/live.sqlite" --backup "/srv/books/state/pre-upgrade.sqlite")
"${upgrade[@]}" --plan
# After a successful plan, stop incoming sales and drain the old gateway.
"${upgrade[@]}"
```

A plan reports counts without publishing a backup or changing the ledger. Apply verifies a durable 0400 copy, updates the live database in one write transaction and returns `migrated` with `backup_sha256`. Retain that digest independently. Start the new gateway on the **same database path**, check its `/healthz`, then replay a known order using the buyer's current grant and original idempotency key. Compare the exact reservation ID before resuming sales.

After a timeout, use the same release pair, live path, backup and options. A committed transition returns `already_applied` with the original checksum, even after more orders on that target. If an incomplete attempt left a backup and the predecessor then took new orders, keep the old copy and choose a new backup filename for the retry. A release older than the current ledger cannot authorize fresh sales.

To restore, stop all buyers and writers and verify the retained rollback file against its recorded digest. Reconcile any sales acknowledged after the snapshot against a trusted transaction record before reopening checkout. Copy the backup to a **new** private 0600 file using exclusive creation. Run the matching predecessor release with that restored path and the currently approved grants. Check health and replay a known pre-upgrade receipt. Keep the more recent ledger available for reconciliation and keep only one ledger accepting writes.

Agents can request this procedure from the running core with `GET /v1/guides/standalone-ledger-migration` or MCP `guide` with `{"topic":"standalone-ledger-migration"}`. [Generated command and grant examples](../sdk/standalone/laravel_inventory/README.md) · [Reproducible tests](../tests/README.md#upgrading-a-live-laravel-ledger)

## Sign an update while Laravel owns the ledger

Use this procedure when a frozen project needs an additional private, optional field while Laravel is selling its stock. The native source must remain fenced. Laravel continues to use its existing ledger until you drain its gateway for the final cutover.

1. With the project editor, read `GET /v1/projects/{id}/write-fence` and `GET /v1/projects/{id}/schema`. Match their current project, generation, acquisition ID and definition revision to the trusted predecessor's `handoff.json`. Set `OLD_GENERATION` and `OLD_ID` from that receipt.
2. Start `next.json` from the complete installed definition. For example, append `{"name":"seller_memo","type":"text","private":true}` to the stock resource's fields. Keep its existing fields, the reservation operation and seller policies intact. On the operator's host prepare the manifest below. Review it, then sign on the offline signer.
3. Submit the signed envelope to `POST /v1/projects/{id}/releases` with the deploy credential. If the reply is lost, query `GET /v1/projects/{id}/releases/{sha256}` with the envelope's `sha256` value. With the editor, read `GET /v1/projects/{id}/write-fence/continuity`. Match its `release_sha256`, predecessor and successor to the submitted envelope, previous receipt and current native fence.
4. Set `NEW_GENERATION` and `NEW_ID` from the matching current fence. Export to a fresh directory as shown below. The new `handoff.json` contains the signed transition's identifiers and the new capture's seed digest. Retain it outside source backups. Each further signed revision needs its own capture. An unrelated acquisition or a skipped generation cannot authorize this migration.
5. Follow the live-ledger procedure above to plan and apply from the new release. Keep the same buyer aliases, current grants and database. Confirm a known pre-upgrade purchase by its exact reservation ID before reopening the target gateway.

```sh
nexusctl manifest -out update.json -fence-generation "$OLD_GENERATION" -fence-id "$OLD_ID" next.json
# On the signing host:
nexus-sign sign -manifest update.json -private "$SIGNING_KEY_FILE" -out update.signed.json
```

```sh
# On the export host, after verifying the committed transition:
python3 sdk/standalone/export_inventory.py --url "$NEXUS_URL" --project-id "$NEXUS_PROJECT_ID" \
  --workflow reserve_book --sources-file ./inventory-scopes.json \
  --fence-generation "$NEW_GENERATION" --fence-id "$NEW_ID" \
  --previous-handoff /srv/books/previous/handoff.json --out ./books-next
```

Retrieve the operator recipe with `GET /v1/guides/guarded-ledger-update`. A regular acquisition has no signed transition and returns `404 fence_continuity_not_found` on its continuity endpoint. For rejected changes, compare the proposed definition with the supported field addition before signing another manifest. [Signed release submission](releases.md) · [Source restore](backup.md#restore-a-source-after-an-inventory-handoff)

Resolve outstanding native order responses before signing the next schema revision. Native idempotency keys are bound to their schema version. After an advance, use the authorized native reservation record to reconcile an older purchase. The independent Laravel migration preserves the original Laravel purchase receipts across its supported upgrades.
