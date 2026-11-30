# Security verification

Review date: 2026-11-30. Verification used local PostgreSQL 17, separate project credentials, the application entry points, and disposable provider fixtures.

| Boundary | Evidence |
|---|---|
| Project isolation | Connections use dedicated databases and runtime roles. Tests covered cross-project record, query, file, workflow, cache, session and key use. Real SQL grant checks verified that the runtime account cannot change the schema. |
| Record access | Tests exercised row ownership, role predicates, restricted updates, exact field projections, hidden-field filters and sorting, relationship reads and cross-owner references. |
| Payment | Tests verified provider-authenticated callbacks, scoped lookups, duplicate event receipts, independently reconciled state and local refund requests. Checkout, refunds and third-party delivery still require operator testing in merchant sandboxes. |
| Release admission | Tests rejected invalid targets, digest mismatches and retired signers. A production change succeeded only after authorized signing. Destructive changes additionally require a separate, digest-bound operator approval. A forced failure rolled back a partially attempted removal. |
| Untrusted code and uploads | Tests exercised isolated WebAssembly time/memory limits, Linux syscall restrictions and function-key scope. File tests covered attachment semantics, quotas, duplicates and isolation. |
| Credentials and sessions | Tests covered one-time login, session revocation, OIDC state/PKCE/nonce checks, software passkey assertions, encrypted credential integrity and metadata-only vault reads. |
| MCP and browser | The local console uses an operator session and server-side credentials. MCP tests reject invalid tools and unauthorized resources, and show a stored JSON object resembling a tool call returns as ordinary data. A read-only MCP process exposes no mutating tools. |
| SMS usage after recovery | A two-send project budget was checked against actual local gateway receipts. A restored database rejected new sends for its uncertain hour, including a tenant whose snapshot had no usage row. [Measured results](recovery.md#sms-usage-after-a-logical-restore) |
| Recovered passkeys | Real browser assertions from two pre-backup authenticators returned 401 after logical restoration. Replacement credentials read the original owner-scoped bookstore receipts. [WebAuthn results](recovery.md#restored-bookstore-passkeys) |
| Recovered email credentials | A historical password that opened a private receipt with the previous restore now returns 401. An updated API suppresses sign-in mail to held addresses. The database also rejected registration and magic links issued by an older replica. [Observed HTTP and database results](recovery.md#bookstore-password-changed-after-backup) |
| Recovered project keys | Ordinary HTTP calls to two private restored projects confirmed the default rejection of historical project keys, exact matching of approved service credentials, and one successful replacement editor under concurrent issuance. [Rehearsal](recovery.md#service-keys-revoked-or-rotated-after-backup) |
| Recovery and concurrency | Verified competing last-stock purchases, double bookings, competing drivers, concurrent idempotent writes, lease handling, interrupted transactions, and restoration into a separate cluster. |
| Go dependencies | The first govulncheck found an advisory in the unused OpenPGP package of a transitive module. After upgrading golang.org/x/crypto to v0.59.0, the final govulncheck source scan reported no findings. Module checksum verification, go vet and the race-enabled Go suite passed. |

The evidence covers the tested release and local configuration. High availability, long-duration traffic on the deployment hardware, external provider account configuration, container/host patching and independent security review are operational validation areas. One full-database backup can contain application PII, role password hashes, encrypted credentials and sensitive user records. Keep it and the instance secrets under separate controls. Local automation observes the same authorization boundary as any client.
