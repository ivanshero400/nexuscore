# Whole-instance recovery verification

**Passed on 2026-11-30.** Two NexusCore binaries were built from the working tree for the source and recovery instances. The source hosted a frozen project with inventory, a related order, a private decimal cost and a 1 MiB attachment. The drill stopped the source core before taking the cluster dump and stopped the source PostgreSQL service before starting recovery.

| Check | Observed result |
| --- | --- |
| Backup | `ops/backup.sh` wrote 2,146,264 bytes with mode `0600`. A second write to the same path failed and left its SHA-256 unchanged. |
| Restore | `ops/restore.sh` restored PostgreSQL 17 into a fresh volume on a separate internal Docker network. The rebuilt core authenticated with the original database password. The recovery database and API published zero ports. |
| Project identity | The original and restored project IDs matched, `74bc80321920d1ad34276575`. |
| Definition | The full schema response matched version 1, production mode, digest `9a70b41b802026ebdf604cd5e32cd9c1fd92bacd39f68ce68b5f8293c9f7103e`. |
| Data and authorization | Both original row UUIDs and their foreign-key relationship matched. The original reader key retrieved both records, omitted the private cost and returned HTTP 403 on a write. The original editor retrieved the exact private decimal value. |
| Attachment | Metadata, original content ID and all 1,048,576 downloaded bytes matched. SHA-256 was `fbbab289f7f94b25736c58be46a994c441fd02552cc6022352e3d86d2fab7c83`. |
| Freeze | The restored editor's direct schema update returned HTTP 409 with `production_frozen`. |

Reproduce locally with `python3 tests/recovery.py --go /path/to/go`. The check requires Docker Compose, OpenSSL, cached Go module dependencies and local `alpine:3.23` and `postgres:17-alpine` images. It creates isolated disposable clusters and supplies the public release key, database password and instance admin credential from the test deployment configuration. The fixture's private signing key stays outside both application containers and the SQL dump. The production recovery procedure also requires restoring separately managed configuration and secrets. [Operator guide](../docs/backup.md)

## PostgreSQL crash with the core online

The release-candidate binary returned `500 internal_error` for valid project-key writes during a database outage. One run also returned 500 on the first tenant read after readiness had recovered. PostgreSQL readiness uses the control database, while a tenant request can reuse a separate pooled connection.

The post-RC core maps transient database connection failures during project-key authentication or transaction setup to `503 database_unavailable`. When a pooled connection has closed, the core retries the credential lookup or transaction setup once. The application operation and its commit execute outside that retry.

The fixture used Linux AMD64, PostgreSQL 17 on a fresh Docker volume, and two frozen projects with 12 acknowledged writes each. It sent SIGKILL to PostgreSQL, checked that readiness and both project writes returned 503, then restarted the same database container. The same core process and project keys continued serving. Both definitions and all 24 original records survived, with their IDs, payloads and replay receipts intact. Resubmitting each outage request twice created one row in each project. Changing the request under the same key returned 409. A project key still received 403 when reading the other project.

In the recorded run, the first healthy response arrived 708.446 ms after issuing the Docker start command. The first subsequent successful project list arrived at 723.054 ms. These measurements cover a single local database with its original volume. Multi-node failover and volume loss require separate drills. [Recorded JSON](database-recovery.json) · [Reproduce the test](../tests/README.md#postgresql-crash-with-the-core-still-serving)

## Physical PostgreSQL standby promotion

The maintenance build from `3afaf09` ran against PostgreSQL 17.12 on Linux AMD64. Two local database containers had independent data volumes. A physical base backup included the first frozen project. The second project, its SQL database and its project key were created after the standby was streaming. The fixture checked that the receiver was attached to the expected primary and that the servers had the same PostgreSQL system identifier. It then selected the named standby for synchronous replication and observed `remote_apply` with replication state `sync`.

Immediately after the final HTTP insert returned, the runner sent SIGKILL to the primary. It issued no intervening WAL catch-up command. The original core returned `503 database_unavailable`. With the old primary stopped, the test promoted the standby and started a fresh core with the original credentials and trust configuration pointed at the newly writable database.

| Check | Observed result |
|---|---|
| Last acknowledged write | The original project key retrieved the same record ID and content. |
| Both frozen projects | Both definitions and all 15 pre-crash records matched. Replaying each original write returned its original record. |
| Attachment | All 262,144 bytes matched. |
| Authorization | The revoked credential and the valid credential presented to the other project both received HTTP 403. |
| New primary | A fresh insert and its replay returned one new record. |

The promotion call, including the fence and write checks, took **604.448 ms**. The first verified HTTP read completed **969.272 ms** after the kill command. This interval includes checking old-core readiness, issuing promotion, launching the new core and reading the last record. A second run with fresh volumes repeated all checks in 654.575 ms from the kill command to the verified read. The harness selected the replacement endpoint explicitly and both servers ran on one host. Automatic failure detection, routing, host loss and rebuilding redundancy after promotion remain deployment-specific. [Raw results](postgres-promotion.json) · [Reproduce the drill](../tests/README.md#physical-postgresql-standby-promotion)
