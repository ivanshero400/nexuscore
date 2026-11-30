# Dynamic resources, relations and stable names

Submit the full project definition to `POST /v1/projects/{id}/schema/plan` with the current `base_version`. An editor can apply it in development through `POST /schema` under the same project prefix. Production updates use the signed release endpoint. The plan includes native rename operations, additive changes and errors that identify incompatible changes.

## Resources and fields

Each resource creates a native PostgreSQL table with an automatically generated UUID primary key named `id`. Select the field types below in the JSON definition. Names use lowercase identifiers up to 48 characters. A resource supports up to 128 fields, and a project supports up to 128 resources.

| Type | PostgreSQL | Request example |
|---|---|---|
| `text` | text | `"Coffee"` |
| `boolean` | boolean | `true` |
| `integer` | bigint | `17` |
| `number` | double precision | `1.5` |
| `decimal` | numeric | `"19.95"` preserves the decimal digits |
| `uuid` | uuid | Standard UUID string |
| `date` | date | `"2026-11-30"` |
| `timestamp` | timestamptz | `"2026-11-30T09:00:00Z"` |
| `json` | jsonb | JSON values, including objects and arrays |
| `bytes` | bytea | Base64 string |

Set `required` for a non-null column, `unique` for uniqueness, `indexed` for a lookup index and `private` to restrict visibility. A UUID field with `"references":"products"` points to a row in the products table and receives a native foreign key. Adding `unique` on that reference gives a one-to-one relationship. For a many-to-many relationship, create a join resource with references to both endpoint resources. A declared `owner_field` must identify a required UUID field without a resource reference. Record UUIDs identify application data independently of schema revisions.

## Rename an existing resource or field

Use the optional definition property `id` to identify each schema object across versions. Resource IDs are unique in the project. Field IDs are unique within their resource. Choose 1–64 letters, digits, hyphens or underscores, starting with a letter or digit. These IDs are metadata and remain stable when the public API name changes.

For example, the following is a minimal resource in the `resources` array.

```json
{"id":"catalog-01","name":"products","fields":[
  {"id":"column-sku","name":"sku","type":"text","unique":true}
]}
```

Change `name` from `products` to `inventory` and `sku` to `code`, preserving both `id` values. Update references, ownership declarations, workflow steps, access policies and clients to use the new public names. Plan the definition and inspect the named rename operations. On apply, PostgreSQL renames the existing table and column within the migration transaction, preserving record IDs, values, foreign keys, uniqueness and indexes. Requests begin using `/data/inventory` and field `code` at the new revision.

For a project created with only names, first add IDs under the current names and apply that version. The following version can rename the objects. A rename to a name occupied in the current version, swapping names in one version, removing a field, altering its type, or dropping an assigned stable ID produces an error. An old name becomes available for a distinct new object in a later revision. An existing optional field can be made private. Adding a required field to an existing resource or weakening a private field requires an explicit data or permission migration outside this additive compiler.

## Removal plans

The ordinary schema route rejects dropping a table or a column. The engine has a dedicated removal-only migration. A preview lists each resource or field, its stable ID when available, and a SHA-256 digest covering the full previous and proposed engine definitions. A trusted control-plane approval must authorize that exact transition. Knowing a digest alone grants no permission.

Keep surviving resources and fields unchanged in a removal revision. Use explicit empty arrays when deleting every resource or every field of a surviving resource. An unexpected dependency in a surviving database object aborts the transaction, including earlier removals in the same plan. Removing a table deletes every row present when the operation runs. Recovery of the deleted values requires a suitable backup.

### Operator approval and deployment

1. A project editor posts `{"base_version":3,"spec":FULL_TARGET_DEFINITION}` to `/v1/projects/{id}/schema/removals/plan`. Inspect `removals`, `project`, `mode`, `base_version`, `base_digest`, `target_digest` and `approval_digest`. The plan describes the objects and data that would be deleted.
2. An operator reviews the intended effect and identifies a restorable backup. Using the platform administrator credential, post the **same proposal** to `/v1/projects/{id}/approvals` with three additional fields: `"approval_digest":"<exact plan digest>"`, `"confirm_data_loss":true`, and `"backup_reference":"<operator's backup identifier>"`. The response includes `expires_at`. The API records the reference as the operator's attestation; it does not contact or inspect the referenced backup.
3. In development, the editor posts the same proposal and `approval_digest` to `/v1/projects/{id}/schema/removals/apply`. In production, the deployer submits the signed envelope for that target and its exact base to the regular `/releases` endpoint. Use the site's normal offline signing procedure.
4. The approval expires after 30 minutes. It is valid only for that project, mode, base version and target definition. A successful migration consumes it inside the same transaction as native DDL and version publication. Retrying an already-applied signed release returns its original receipt. Failure preserves the prior schema and an unexpired approval can be retried.

The platform administrator credential represents the operator who explicitly confirms data loss. Keep it outside client applications and routine agent sessions. Take a fresh preview after freezing, since an approval issued in development does not transfer to production. Remove or revise dependent workflows, policies and other definitions in a separate revision before requesting the removal.

## Compound indexes and uniqueness

Declare up to sixteen named compound indexes per resource. The following declaration on a follow resource uses a native PostgreSQL unique constraint to allow each follower/followed pair exactly once.

```json
{"indexes":[{"name":"follow_pair","fields":["follower_id","followed_id"],"unique":true}]}
```

Use two to eight distinct fields in B-tree order. For a non-unique lookup index, omit `unique`. PostgreSQL's ordinary unique semantics allow repeated null values; mark each component required when absence must be impossible. Adding a constraint to populated data checks existing rows and returns a conflict if they contain duplicate pairs. The migration then rolls back.

An existing index can follow stable-ID table and field renames. Update its declared field names in the same revision and retain the index name and column order. Changing the fields or uniqueness of a retained index requires an explicit migration. When an approved removal drops a column, its preview includes the names of the dependent compound indexes PostgreSQL will drop with it.
