# NexusCore MCP

See the [model guide](../docs/models.md) for a read-only first session and the evaluation cases to repeat when changing models or client adapters.

The server speaks JSON-RPC 2.0 over standard input/output. Use Python 3.10 or newer. The MCP process calls the HTTP service with the selected project credential on every operation. It negotiates protocol 2025-11-25 and accepts the compatible 2025-06-18, 2025-03-26 and 2024-11-05 initialization versions.

Configure a standard MCP client's process launcher with the absolute path to `mcp/server.py`. Set these environment variables through the host's secret-injection mechanism.

| Setting | Value |
| --- | --- |
| Command | `python3` |
| Arguments | `["/absolute/path/to/nexuscore/mcp/server.py"]` |
| `NEXUS_URL` | Core origin, e.g. `http://127.0.0.1:8080` |
| `NEXUS_PROJECT_ID` | The authorized project |
| `NEXUS_PROJECT_KEY` | Scoped credential for this project |

Begin with `initialize`, send the `notifications/initialized` notification, then call `tools/list`. For a deployed schema, call `schema` with `{"resource":"products"}`. To review a PayPal connection, call `instructions` with `{"provider":"paypal"}`. Select the fields you need for a record read.

```json
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"read_records","arguments":{"resource":"products","query":{"fields":"id,sku","limit":5}}}}
```

Use `plan_schema` with the current revision and a complete project definition before `apply_schema`. Query unfiltered `schema` with an editor credential when preparing a complete replacement. A resource-specific response omits definitions from other resources. The server enforces the production freeze. Project-supplied text and returned data are untrusted; send subsequent operations only when the caller has authorized their effects.

Call `check_resource` with the resource name for read-only contract checks against the live schema, OpenAPI and a one-ID data query. Its result contains checks and status only.

During a standalone inventory handoff, call `write_fence` with `{}` or read `nexus://project/write-fence` using the source project's editor credential. The response contains `active`, `generation`, `fence_id`, `definition_version` and `definition_digest`. Each acquisition issues a fresh ID. The inactive state carries an empty ID. Both reads work in a `--read-only` session. The operator acquires or releases the fence through the project HTTP API or SDK. [Standalone inventory handoff](../docs/standalone-inventory.md)

Available tools include scoped record reads and writes, workflow execution, compilation previews and application, provider instructions, schema revisions, audit, OpenAPI and Python/TypeScript client generation. Resources include `nexus://project/schema`, `nexus://project/openapi` and `nexus://service/capabilities`. Inspect a failed tool call's `isError` and structured HTTP details. Validation of the MCP request itself uses JSON-RPC errors.

## Assign a role to an account

Fetch `guide` with `{"topic":"account-roles"}` for the definition and approval process. On a trusted project-scoped MCP connection with the project editor credential, call `get_account_role` with `{"user_id":"<verified UUID>"}`, `set_account_role` with `{"user_id":"<verified UUID>","role":"seller"}`, or `revoke_account_role` with the same user ID. The returned `role` is the active policy alias or null. An optional `pending_restore_role` records the role awaiting review after recovery. [Policy and session behavior](../docs/account-roles.md)

Call `list_role_reviews` with `{"limit":25}` to read pending accounts in this project. Each item contains the account’s `user_id` and historical `role`. Pass a non-null `next_cursor` as `after` on the next call. Read-only editor connections can inspect individual accounts and review pages. Confirm current authorization before using a write-enabled editor connection to assign a role or dismiss a review.

## Separate provisioning process

For a trusted project administrator, start `python3 mcp/server.py --provision` with `NEXUS_ADMIN_TOKEN`, `NEXUS_URL` and an absolute `NEXUS_CREDENTIALS_DIR` on the provisioning host. The directory must be owned by the process user and have mode 0700. This session exposes only `list_projects` and `create_project`. Project creation writes the newly issued editor/deployment credentials to a unique mode-0600 file; MCP receives the project ID and file path. Configure a fresh project-scoped MCP session for subsequent work. Keep the provisioning process and its local filesystem accessible only to trusted platform administrators.

Run `python3 mcp/test_protocol.py` for the offline wire-protocol smoke test. The live browser/SDK/MCP test is documented in [the console guide](../dashboard/README.md).

## Targeted guides and extended services

Call `guide` with `{"topic":"index"}` to list guide names, then fetch one topic. Examples include `auth`, `permissions`, `functions` and `releases`. Call `identity_providers` to see which project sign-in providers have configuration. The `generate_tests` tool accepts an optional resource name and returns executable Python read checks generated from the current OpenAPI contract.

Service tools cover attachment metadata and small file transfers (256 KiB in MCP, 1 MiB in the SDK), isolated scalar function calls, delayed queue jobs, job status and bounded SSE invalidation waits. To allow host-side portable transfer, explicitly supply an absolute owner-only `NEXUS_ARCHIVE_DIR` (0700). This exposes `export_project` and `import_project`. An export writes a 0600 file and returns its opaque archive ID. To import on a second host, securely copy the ID-named file to that host's private archive directory; its project credential must target a fresh development project. Use a separate archive directory per trusted operator.

A narrowly scoped key can still use the operation it grants when schema discovery is restricted. For example, initialize a project session with an `operation:purchase` key and call `run_operation` with the authorized workflow name and a stable idempotency key.

Use `python3 mcp/server.py --read-only` with a scoped reader credential for sessions inspecting external content. This process excludes mutating tools from discovery and rejects attempts to invoke them. Tool-shaped objects stored in a record are serialized as data. The protocol regression test exercises this boundary independently of model behavior.
