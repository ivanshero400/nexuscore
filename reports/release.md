# NexusCore v0.1.0-rc.1 — local release gate

**Result on 2026-11-30:** the self-hosted release candidate passed its local acceptance gate. The reference Compose deployment returned a healthy API on loopback, with a separate PostgreSQL service and a real store project. No public service or paid provider account was used.

| Gate | Result |
|---|---|
| Build and source checks | Six static Linux executables built for AMD64 and ARM64. The full Go suite ran with the race detector and disposable PostgreSQL DSNs. Go vet, module checksum verification and govulncheck passed. AMD64 was executed. ARM64 was cross-compiled. |
| External clients | A real Chromium browser tested the independent console at desktop and mobile sizes. Standard-input/output MCP and Python and TypeScript clients read the same live record. The generated client and read-contract test were exercised. A read-only MCP regression rejected a stored tool-shaped instruction as an executable action. |
| First installation and persistence | Clean Compose installation, project creation, data writes, vault metadata and persistence after container recreation passed. [Install drill](install.md) |
| Development and release | JSON/YAML CLI validation, dry-run, native schema application, stable-ID renames, freeze, correct target signature, independent approval for removals, and replay without a second mutation passed. A signed staging release was accepted by its own target; a package signed for the production environment was refused there. |
| Five independent projects | Store concurrency, social post visibility and unique follows, booking conflicts, exclusive trip assignment and knowledge relationships passed over HTTP. Application data writes continued after freeze. |
| Data, integrations and operators | Database grants, owner-scoped sessions, private projections, filtered relationship queries, revision-bound cursors, cache, files, scoped vault, queue leases, notifications, SSE, signed outgoing callbacks, triggers, scheduled jobs and rollback of failed transactions were exercised. Payment, identity, SMTP and object-store adapters used local fixtures. |
| Restore and transfer | Full backup restored a frozen project, its original credential, rows, relationships and a 1 MiB attachment to a new isolated cluster. Portable transfer kept identifiers and validated relationships before commit. [Recovery drill](recovery.md) |
| Load | A frozen Compose candidate processed 1,813 successful requests/s at an offered 2,000/s for ten seconds. A separate final-binary run used 64 clients, 20-second stages, authentication, PostgreSQL reads/lists/inserts and a frozen project. See the measured figures below. |

## Final-binary load on the shared local host

| Offered requests/s | Successful requests/s | Offered requests | Dropped before dispatch | HTTP error count | P95 end-to-end |
|---:|---:|---:|---:|---:|---:|
| 1,000 | 999.72 | 20,000 | 0 | 0 | 7.214 ms |
| 2,000 | 1,990.59 | 40,000 | 170 | 0 | 78.741 ms |
| 3,000 | 2,186.54 | 60,000 | 16,106 | 0 | 139.781 ms |

The high water mark at 3,000 offered requests/s included substantial load-generator shedding. The stages lasted 20 seconds each and shared hardware with other processes. The raw reports contain latency distributions, process CPU, RSS, observed database connections, request mix and timings. The queue timing in these reports describes the load generator. Measure worker dispatch lag separately for a deployment's real background workload. [Final binary](load-final-binary.json) · [Compose candidate](load-release.json) · [Baseline and pool tuning](verification.md)

### Webhook delivery after worker loss

A follow-up on Linux AMD64 ran the release candidate core and webhook worker against a fresh PostgreSQL 17 container with a temporary in-memory filesystem. The local receiver committed each effect to a SQLite file. After it committed the first delivery, the test killed the worker before it received the HTTP acknowledgment. The replacement delivered all 96 other jobs before retrying the interrupted job. That retry arrived 61.083 seconds after the first delivery. The receiver verified 98 signatures and recorded 97 unique effects. Its primary key on the delivery ID prevented a second effect.

| Cohort | Jobs | P50 | P95 | P99 |
|---|---:|---:|---:|---:|
| Immediately eligible backlog | 64 | 353.086 ms | 490.814 ms | 498.585 ms |
| Scheduled two seconds ahead | 32 | 549.063 ms | 591.674 ms | 594.355 ms |

A second run on another fresh cluster repeated the 98 signed deliveries and 97 unique effects. Its interrupted delivery returned after 60.758 seconds. Its immediate and delayed cohorts had P95 dispatch times of 320.829 ms and 446.338 ms. A separate cancellation during an active run removed the owned worker processes, core and database container.

Times run from the database's recorded eligibility time to arrival at the HTTP handler. They include the worker's polling interval, queue backlog and loopback transport. This single-worker recovery measurement covers one burst on a shared host. [Measured JSON](queue-recovery.json) · [Reproduce the experiment](../tests/README.md#webhook-worker-recovery-and-dispatch-delay)

### Post-RC database recovery fix

During a PostgreSQL crash the tagged binary returned a generic 500 for project-key writes. The maintenance build returns `503 database_unavailable` on the tested outage path and reconnects to tenant databases after readiness returns. The drill replayed 24 committed writes and checked both project boundaries. [Measurements and reproduction](recovery.md#postgresql-crash-with-the-core-online)

## Selective discovery

For the store fixture, fetching the complete schema took 1,303 response bytes. Selecting the product resource took 460 bytes, and selecting only its SKU and title definitions took 301 bytes. The measurement counted uncompressed HTTP response bodies. [Discovery measurements](discovery.json)

## Delivery and remaining validation

The distribution contains the source, embedded SQL migrations, Docker and Compose definitions, standalone console, MCP server, SDKs and generators, examples, automated tests, bilingual installation instructions and operator guides. The architecture-specific binary archives contain the core, compiler client, signer, WASM worker, SMTP worker and webhook worker. Configure production ingress and provider credentials on your own installation; then perform the provider smoke tests and capacity checks described in the status document. [Feature status](../STATUS.md) · [Security verification](security.md)
