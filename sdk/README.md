# Client libraries

The Python and TypeScript clients call the same versioned HTTP API as the console. Provide the service origin, project ID and scoped credential on a trusted backend. Both clients refuse cleartext remote connections and redirects. The Python library needs only the standard library. The TypeScript library targets ES2022 and the built-in Fetch API.

```python
from nexuscore import NexusClient

core = NexusClient.from_env()
definition = core.schema("products")
items = core.records("products", query={"fields":"sku,unit_price", "limit":20})
instructions = core.instructions("paypal")
```

Add `sdk/python` to `PYTHONPATH` and set `NEXUS_URL`, `NEXUS_PROJECT_ID` and `NEXUS_PROJECT_KEY`. To plan a change, use `change_schema(base_version, full_spec)`; after review, pass `plan=False` to apply. Send financial quantities as decimal strings. For business operations pass the same idempotency key on every retry of the same request.

```typescript
import { NexusClient } from "./index";
const core = new NexusClient(coreOrigin, projectId, projectCredential);
const rows = await core.list("products", { fields: "sku,unit_price", limit: 20 });
const order = await core.operation("purchase", { product: productId, quantity: 1, number: orderNumber }, requestKey);
```

Both SDKs include project schema reads, projected data reads and writes, workflow calls, provider instructions, payment operations, revision history, audit and OpenAPI. Use an exact decimal field for financial amounts. JavaScript integers outside its safe-integer range require a lossless JSON reader.

To cancel a function request in a TypeScript runtime that supports `AbortSignal.any`, pass the caller's signal to `core.runFunction("quote", ["3"], signal)`. The SDK also enforces its 15-second transport deadline. If execution finishes before the core observes cancellation, the caller can lose the response. [Function execution and metrics](../docs/worker.md)

## Account roles

Use a trusted project editor client to inspect, assign or revoke a role for a verified project user UUID. PUT replaces the previous role, including for an already signed-in user in a frozen project. A cleared assignment returns `role: null`. Keep the editor client on the trusted backend. [Define and enable account roles](../docs/account-roles.md)

| Operation | Python | TypeScript |
| --- | --- | --- |
| Inspect | `core.get_account_role(user_id)` | `await core.getAccountRole(userId)` |
| List roles awaiting restore review | `core.list_role_reviews(limit=25)` | `await core.listRoleReviews({limit: 25})` |
| Assign | `core.set_account_role(user_id, "seller")` | `await core.setAccountRole(userId, "seller")` |
| Revoke | `core.revoke_account_role(user_id)` | `await core.revokeAccountRole(userId)` |

After database recovery, each review page contains `items` with `user_id` and the historical `role`. Pass the page’s `next_cursor` as `after` until it is null. The page limit is 1–100 and defaults to 25. An individual account lookup reports its active `role` and, when present, its `pending_restore_role`. Confirm the user’s current authorization independently before assigning a role. Revoke to dismiss the review and clear the assignment.

Run `python3 tests/run_account_role_clients.py --core /absolute/path/to/nexus --output role-clients.json` from the source root to verify both SDKs and MCP. Use Node 24, Python 3.10+ and a local Docker daemon with `postgres:17-alpine` cached. The test creates and removes its own private project database.

## Generate typed project reads

With the intended reader credential configured, run `python3 sdk/python/nexus_codegen.py python > project_client.py`. The generator reads the live visible schema. It emits resource-specific row types and typed `list_RESOURCE` and `get_RESOURCE` methods over the bundled transport. Fields are optional in read types because callers can select projections. Use the generated Python class with `ProjectClient.from_env()`.

For TypeScript use `python3 sdk/python/nexus_codegen.py typescript > project.ts` and place the generated file next to a copy of `sdk/typescript/index.ts`. Both modes accept `--schema path/to/spec.json` to generate from a saved definition. MCP clients can request the same source with `generate_sdk` and a `language` of `python` or `typescript`. Generate using the credential intended for the consumer so private field names stay out of published type declarations.

## Contracts and service modules

To generate an executable read-only test from the running OpenAPI document:

```sh
export PYTHONPATH="$PWD/sdk/python"
python3 sdk/python/nexus_contract.py --resource products > /tmp/check_products.py
python3 /tmp/check_products.py
```

Omit `--resource` to include every readable resource. The test checks bounded lists, projections and record UUIDs using your configured project credential. Empty resources pass list validation; add application-specific business tests for data-dependent behavior. The MCP tool `generate_tests` returns the same source.

Both SDKs expose targeted core recipes (`guide`), public identity status (`providers`), atomic batches, project file list/upload/download/delete, isolated function calls, queue submission and worker leases, portable project import/export and resource invalidation streams. Python `events(resource, after)` yields integer event IDs; TypeScript `events(resource, after)` yields decimal strings. Reconnect using the last received ID and fetch updated records through the usual authorized data route.

Portable archives are bytes in both SDKs. Keeping the original archive bytes preserves large integers across runtime languages. Store archives in a private location and import into a new development project. Attachments are project-wide; applications can reference a file's returned ID in a resource field.

For immutable catalog reads, export a selected resource to Flask, PHP or Laravel with multiple scoped source credentials. Both SDKs can also fetch the caller’s raw snapshot bytes. [Catalog export and SDK calls](../docs/standalone-catalog.md)

To generate a standalone Flask service for selected frozen project expressions, use the operator exporter. [Flask export](../docs/standalone-flask.md)

An independent Laravel reservation service enforces captured seller partitions and records durable idempotency receipts. [Workflow exporter](../docs/standalone-inventory.md)

## Source write fence

A trusted project editor can pause new resource and definition writes for a handoff. Read the frozen definition and the current generation before the transition. Each successful acquire or release advances the generation. A conflicting transition returns HTTP 409. After a lost response, read the current state before taking further action.

```typescript
const definition = await core.schema();
const state = await core.writeFence();
if (definition.mode !== "production" || !definition.digest || state.active) {
  throw new Error("Expected a frozen source with an available write fence");
}
const acquired = await core.setWriteFence({
  expected_generation: state.generation,
  active: true,
  definition_version: definition.version,
  definition_digest: definition.digest,
});
```

Keep the acquired `generation` and `fence_id` together through export and cutover. On an authorized release, pass both original values along with the original definition version and digest.

```typescript
await core.setWriteFence({
  expected_generation: acquired.generation,
  active: false,
  fence_id: acquired.fence_id,
  definition_version: acquired.definition_version,
  definition_digest: acquired.definition_digest,
});
```

In Python use `core.write_fence()` and `core.set_write_fence(expected_generation, active, definition_version, definition_digest, fence_id=None)`. Omit the ID on acquire and supply the acquired ID on release. The live SDK/MCP test runs with `python3 tests/run_write_fence_clients.py --core /absolute/path/to/nexus`. [Handoff and recovery procedure](../docs/standalone-inventory.md)

## Retry a native record batch

Use a trusted backend with a built-in writer or editor credential. Save one key and its ordered operations with the business request before sending. Pass the same values when retrying after a timeout. A batch of GETs requires the built-in reader, writer or editor role and returns current data on every request.

```python
results = core.batch(operations, idempotency_key=saved_key)
```

```typescript
const results = await core.batch(operations, savedKey);
```

Supply 1–50 record operations. Results follow input order. Inspect the machine-readable instructions at `GET /v1/guides/batch` for the HTTP request and error codes. [Two-resource example and recovery behavior](../docs/workflows.md#atomic-batches-of-record-operations)
