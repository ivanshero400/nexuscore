# Generate a Laravel backend from a frozen project definition

Use this exporter to start an independent Laravel service with an empty database and the same supported resources and named role rules as a frozen NexusCore definition. It compiles all the declarations in that definition together. A seller role that can edit its own books on the source receives the same method, field and row restrictions in Laravel. The destination operator decides which roles to activate by issuing new credentials.

Agents can retrieve the current procedure with `GET /v1/guides/standalone-laravel-project` or the read-only MCP `guide` tool with `{"topic":"standalone-laravel-project"}`.

## Select the source revision

Apply your desired definition in development and freeze the project. Read `GET /v1/projects/{id}/schema` as its editor and check the project, version and digest. The [publisher example](../sdk/standalone/examples/publisher-project.json) uses two resources and two named roles. Each seller has its own books and publishers. A method granted on books does not grant it on publishers.

From the NexusCore source directory, set `NEXUS_URL`, `NEXUS_PROJECT_ID` and the private editor credential `NEXUS_PROJECT_KEY` in the process environment. Use an HTTPS origin or a loopback HTTP origin. Run a preflight before selecting an output directory.

```bash
python3 sdk/standalone/export_project.py --url "$NEXUS_URL" --project-id "$NEXUS_PROJECT_ID" --plan
python3 sdk/standalone/export_project.py --url "$NEXUS_URL" --project-id "$NEXUS_PROJECT_ID" --out ./publisher-laravel
```

Read the machine-readable preflight result. It includes `supported`, an inventory and issues with JSON Pointer paths. Exit code 0 means the definition passed. Exit code 2 means at least one declaration is unsupported. Exit code 1 indicates a source, credential or output error. When an unsupported declaration is reported, use its path in the definition to locate it. Only a supported definition can produce a release. Choose a fresh directory for `--out`. The tested deployment uses Linux, 64-bit PHP 8.3+ and PDO SQLite linked to SQLite 3.37+ for STRICT tables. Inspect the generated `manifest.json` for the source revision, resources and compiled grants, then follow the [generated README](../sdk/standalone/laravel_project/README.md) for Composer, private storage, credential issuance and two real HTTP requests.

## What travels with the definition

| Part | Coverage |
|---|---|
| Storage | Each declared resource gets its own SQLite table. Supported field types are text/string, integer/int/bigint and boolean/bool, plus UUID foreign keys to another declared resource ID or the same resource ID. Fields can be required or private. The generated SQL migration initializes a fresh database. |
| Authorization | Named service roles, explicit per-resource GET/POST/PATCH/DELETE grants, permitted fields and fixed non-null text, integer or Boolean row matches. Access requires a matching role credential issued by the generated service's operator. |
| API | List, create, read, patch and delete records through the generated Laravel router. Field projection and bounded list pagination use the granted fields. |
| Declarations beyond this profile | Bare UUID fields, fixed UUID row matches, user-declared indexes or uniqueness, resource ownership, assigned-user sessions, custom functions, workflows, triggers and schedules require additional target support. The preflight reports affected declarations and blocks generation. |
| State outside the frozen definition | Records, files, user accounts, passwords, service keys, provider settings, secrets and payment state belong to their own stores. The exported service starts with fresh state. Configure per-client rate limits, operational quotas and audit collection for the new deployment. Inspect those dependencies before planning a cutover of an existing site. |

A storefront can add a buyer-facing read role in its own development definition. For example, the following entry in `policies` grants a buyer-facing backend access to published books. The backend keeps that role's bearer on the server. Add the role before freezing and grant it explicitly in the destination's private grant file. The bookstore example walkthrough provisions only the two seller roles declared in its sample definition.

```json
{
  "buyer": {
    "books": {
      "methods": ["GET"],
      "fields": ["title", "price"],
      "match": {"published": true}
    }
  }
}
```

This profile generates the backend for an independent client or dashboard. The caller's frontend and rendering code remain separate. To transport a captured, read-only catalog, use the [catalog exporter](standalone-catalog.md). The [reservation exporter](standalone-inventory.md) covers a different profile with opening stock, durable purchase receipts and supported ledger upgrades.

## Link books to publishers

The related-publisher example gives the `catalog` service CRUD access to a shared `publishers` table. Sellers `east` and `west` each manage their own books and can read publisher names. In this definition `books.publisher_id` is a required UUID reference to `publishers`. The optional `distributor_id` points to the same table. [Complete example definition](../sdk/standalone/examples/publisher-relations.json)

| Step | Request on the generated service | Result |
|---|---|---|
| Create a publisher as `catalog` | POST `/v1/projects/{id}/data/publishers` with `{"name":"Harbor Press"}` | Save the returned record ID. |
| Create a book as `east` | POST `/v1/projects/{id}/data/books` with `{"title":"Coastal Atlas","publisher_id":"<returned UUID>"}` | The book belongs to east. The distributor can be omitted or explicitly set to `null`. |
| Read the publisher name as `east` | GET `/v1/projects/{id}/data/publishers/<returned UUID>?fields=name` | The separate grant on publishers permits this read. Reads of books return the allowed references as IDs. |
| Reassign or clear a reference | PATCH the book with another existing `publisher_id`, or with `{"distributor_id":null}` to clear the optional reference | Clearing the required publisher is refused. Deleting a publisher still referenced by any book returns HTTP 409. |

The database enforces the existence of referenced rows. Every GET of a parent or child runs that resource's own row and field policy. A visible ID alone gives no permission to read the parent. A writer with a known parent ID may link to it even if their role cannot read it. Use shared parent resources for this pattern. A requirement such as “a book may reference only this seller’s private publishers” needs an authorization check covering both records. This export profile cannot enforce that rule.

Use individual CRUD requests for parent and child records. Nested joins and the native relationship-query route are outside this target. Provisioning initializes a fresh SQLite database. Changing the definition of an installed CRUD service requires a separate migration.

## Verify the boundary

After export, run the destination with its own `NEXUS_PROJECT_DB` and `NEXUS_PROJECT_GRANTS_FILE`. It can run while the source and its PostgreSQL database are offline. Test at least two distinct grants, including a write and a read of the same UUID by a different seller. Verify the seller's fixed column and any private fields are absent from the API response. Keep the schema and current grant configuration with a recoverable copy of the live database.
