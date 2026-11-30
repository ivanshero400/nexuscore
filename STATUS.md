# NexusCore release checkpoint

**State:** local release candidate with native PostgreSQL, standalone HTTP, MCP, SDKs and a separate browser console. Includes compound unique constraints, scoped relationship queries, declarative schedules, transactional event triggers and project-scoped TTL caching. The deployment is private. No live provider credentials or paid accounts were used.

## Verified scope

- Independent browser, server clients and MCP create, describe and use project resources. Real SQL tables store the records. Dynamically generated OpenAPI and partial resource projections are exercised by the clients.
- Separate project databases, runtime/migrator logins, revocable scoped keys, owner-bound user sessions, role/field/row policies and ACID workflows. The test suite exercises wrong-project, wrong-field and wrong-role cases and racing business updates.
- Development changes, stable schema IDs, lossless renames, immutable production, offline-signed updates, independently authorized removals, release replay, signer rotation and restoration. Verified local portability covers tenant data and files; instance backups also include credentials and metadata.
- End-user password and email confirmation, one-time links, recovery and logout. OIDC, Google, Facebook, X, SMS verification and passkeys have local protocol or adapter tests. A virtual authenticator performed a signed assertion. Payment checkout, capture, refund and provider event reconciliation use project-bound, server-side settings.
- Transactional recipient-only inboxes, read receipts and an optional TLS SMTP queue worker. Local acceptance verified two user sessions, actual TLS mail delivery and concurrent quota enforcement.
- File storage and private S3-compatible mirroring, durable queues and signed outgoing webhooks. The core supports selective SSE invalidations, declarative functions executed by a separate Linux WASM worker, and pg-backed business transactions.
- The store, social, booking, ride and knowledge examples use only public APIs and project definitions. Every example was tested before and after freeze. A separately built UI and two SDKs read the same projected data.
- Clean Compose install, real persistence across container recreation, backup recovery into an isolated cluster, interruption during a write and continuation from the previous committed state were tested. The ARM64 binaries were cross-compiled. Runtime verification used Linux amd64.
- A replacement webhook worker drained 96 other jobs during an outstanding lease, then redelivered the interrupted job with the same ID. The receiver committed its effect once. [Recovery and measured dispatch delay](reports/release.md#webhook-delivery-after-worker-loss)
- Post-RC maintenance fixed a project request returning a generic 500 when PostgreSQL was offline. The crash drill preserved 24 acknowledged writes and their idempotency receipts across two frozen projects while the original core stayed running. [Database crash evidence](reports/recovery.md#postgresql-crash-with-the-core-online)
- A five-minute frozen-project workload returned 239,936 successful responses at 800 offered requests/s. The generator dropped 64 arrivals. A complete HTTP readback matched every acknowledged insert by count. [Sustained-load results](reports/release.md#five-minute-load-on-one-frozen-project)
- A local client replayed a committed write after losing the response and the serving API process. A peer returned the original record and continued the original cursor. The survivor and a replacement process agreed on all 18 rows and the revoked writer credential. [Replica failover drill](reports/release.md#api-replica-loss-after-a-committed-write)
- After primary database loss, a synchronously replicated PostgreSQL standby promoted on its own volume. A newly connected core recovered the last acknowledged write, both frozen projects and the attachment. [Physical standby promotion](reports/recovery.md#physical-postgresql-standby-promotion)
- An authenticated HTTPS client kept one address through a primary API crash. HAProxy selected the backup, withdrew it when PostgreSQL stopped and restored routing when database readiness recovered. [TLS ingress and automatic failover](reports/release.md#automatic-api-failover-through-tls-ingress)
- A real MinIO server retained a 1 MiB attachment through a restart. The core recovered its exact bytes, isolated identical file IDs by project, and rejected changed remote content or filename metadata without inserting a file. [S3 mirror recovery](reports/release.md#s3-mirror-outage-and-attachment-integrity)

## Deployment-specific validation

- Run merchant sandbox checkout, buyer approval, refund and webhook registration with the chosen provider account and deployment URLs. Live card processing, cash custody, wallet balances, chargebacks and a regulated settlement service are outside this release.
- Configure and test the operator's own OAuth callback domains, SMTP delivery, SMS provider and hardware authenticators. Software tests cover the protocol. External delivery quality and carrier policies depend on the deployment.
- Test the chosen object store, TLS ingress, signing-key custody, backup retention and recovery objectives. Measure sustained load and high availability on the target hardware. Short local benchmark results are evidence for one workload.
- The project API supports documented types, relations, declared policies and workflow actions. Custom functions use a bounded scalar ABI. Add and verify a connector before advertising a new provider. Project imports omit secrets, sessions and provider receipts. Upgrades that change column types or need a domain-specific backfill require an operator migration.
- No public deployment or third-party security certification was performed. Consult the security report and acceptance results when choosing a production rollout.

## Resume

Read reports/verification.md and reports/install.md. Run ops/resume-check.sh for an exclusive build check. Record a new measured result and test the normal API path for any fix. The local release gate is recorded in reports/release.md. Subsequent scheduled runs should check out or reopen this revision, rerun affected regressions, and record a new measurement only when the workload or implementation changes. A longer soak on a dedicated host and real merchant/provider sandbox confirmation remain separate deployment validation items.
