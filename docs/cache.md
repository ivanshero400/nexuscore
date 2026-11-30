# Project TTL cache

The cache stores small JSON values in the project database. Use it for computed responses, temporary lookup results, or short-lived coordination. A full PostgreSQL backup may contain cache data. Portable project transfer omits the cache.

Issue a key with `{"role":"cache:prices"}` through the project's keys endpoint. It can read and write only the `prices` namespace of that project. An editor can access all project namespaces. End-user sessions and ordinary reader and writer keys cannot access this service.

| Method | Project-relative path | Request |
|---|---|---|
| PUT | `/cache/prices/sku_42` | `{"value":{"amount":"12.50"},"ttl_seconds":300,"if_version":"absent"}` |
| GET | `/cache/prices/sku_42` | Returns `value`, `version` and `expires_at`; an expired or absent entry returns 404. |
| DELETE | `/cache/prices/sku_42?if_version=<version>` | Conditionally removes the entry. |

Prefix these paths with `/v1/projects/{id}` and send a bearer credential. The value can be any JSON value, including `null`. A namespace uses 1–48 lowercase identifier characters and begins with a letter. A key uses 1–96 letters, digits, underscores or hyphens and begins with a letter or digit.

Every successful write returns a fresh opaque version string. For an update, copy that string into `if_version` to replace the entry only if its current version matches. Competing calls with the same version produce one success and HTTP 409 for the other. Use `"absent"` for create-only writes. Omitting the condition on PUT or DELETE makes the operation unconditional. Expiration followed by recreation assigns a new version.

Set the TTL to 1–86,400 seconds. A project can cache up to 4,096 live entries and 8 MiB of JSON value bytes across its namespaces, with 16 KiB per value. Writers on separate API instances use the same PostgreSQL transaction lock for quota checks. A quota refusal returns HTTP 429 with code `cache_quota`. Reads immediately hide entries that have reached their database expiry, and later successful writes reclaim expired rows.

Run `go test ./internal/server -run TestCacheLiveHTTP -v` with `NEXUS_TEST_DSN` pointing to a disposable PostgreSQL instance. It creates and archives two projects and verifies namespace and project isolation, expiry, stale versions, concurrent writes, and both storage limits.
