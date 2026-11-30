# Read related records and paginate

Send a JSON body to `POST /v1/projects/{id}/query` with a project reader, writer, editor, scoped read role or end-user session. Use `GET /v1/projects/{id}/schema?resource=posts` to find the available field names and declared UUID references for your credential.

```json
{
  "resource": "posts",
  "fields": ["title"],
  "where": [{"field": "published", "op": "eq", "value": true}],
  "include": [{
    "via": "author_id",
    "fields": ["display_name"]
  }],
  "limit": 25
}
```

A post with a readable author can produce `{"data":{"title":"Release notes"},"related":{"author_id":{"display_name":"Alex"}}}` in the response's `items` array. Missing references and related rows excluded by permissions or related filters return `null`. Supply `include[].where` to filter related rows while retaining the eligible parent. To query incoming links, use the referencing resource as the base and filter its visible foreign-key field by the known UUID.

Select 1–32 fields on each resource. The server supports one relationship hop and up to three distinct outgoing references in a request. It derives the join target from the applied schema. Project roles must have GET permission on each requested resource and access to each link, selected field and filter field. Their row-match policies apply to both sides. In the default mode an end-user session may query owner-scoped resources and sees only its own rows on each side. In assigned-role mode the session requires GET and field grants on each participating resource and must also own rows wherever an owner field is declared. An editor may read private fields. Include `id` explicitly when your client needs it.

Both levels accept up to 16 filters combined with AND. Supply JSON-typed values and use the operators `eq`, `ne`, `gt`, `gte`, `lt`, `lte` and text `search`. The default operator is `eq`. Use `eq` or `ne` with null to test for missing values. The default page size is 25, the maximum is 100 and a projected page may contain up to 8 MiB of row data. Root selection and authorized relationships are evaluated in a single PostgreSQL statement.

## Continue a page

When `next_cursor` is present, repeat the request with the same query and set its `cursor` property to that opaque value. The server returns rows ordered by the immutable UUID in ascending order. A cursor is encrypted and authenticated, expires after 15 minutes, and is bound to the project, principal, schema version, selected fields, filters and page size. A revoked key or session loses access immediately. Changing the schema or query invalidates the cursor.

Each page sees the database at the time of its request. Concurrent inserts with IDs before the current cursor are outside subsequent pages, and updated or deleted records may move into or out of the eligible result. Use a portable project export for a consistent administrative snapshot. Bulk read permissions apply to every page: reader and writer service keys may read all public fields in the project; issue scoped roles to restrict fields and rows, and use end-user sessions for owner-specific data. A page limit bounds one request; callers with a bulk read grant can enumerate their authorized dataset.

Run `python3 tests/query.py --base http://127.0.0.1:8080 --mailbox /path/to/private-test-mailbox` against a disposable instance configured with `NEXUS_AUTH_DEV_MAILBOX` and a test `NEXUS_ADMIN_TOKEN`.
