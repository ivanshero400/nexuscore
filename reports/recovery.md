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

## Named PostgreSQL point-in-time recovery

PostgreSQL 17.12 captured a physical base backup containing one frozen project. A receiver on a separate local volume streamed WAL throughout the drill. After verifying the base with `pg_verifybackup`, the test created and froze a second project, committed records across both projects, revoked a reader key and uploaded a 256 KiB attachment. It created a named restore point and recorded its LSN. After that point the HTTP client deleted a stock row and the file, changed the other project's stock quantity from 4 to 1, and inserted another row. Source reads confirmed all four changes before the archive was sealed. The archive contained three complete 16 MiB segments. The test stopped the source before either recovery.

| Fresh volume | Observed result |
|---|---|
| Absent target name | PostgreSQL exited with code 1 after exhausting the sealed WAL. Its log reported that the configured recovery target had not been reached. It did not promote the server. |
| Recorded target name | PostgreSQL logged the named stop. Its last replayed LSN matched the recorded marker. The system identifier stayed the same and timeline 1 became writable timeline 2. |
| Recovered application | Both frozen definitions, the three original rows and their three idempotency receipts matched. The deleted file's 262,144 bytes matched. The later row and receipt were absent. Reissuing its request produced a new ID, which replayed exactly once in the resulting dataset. |
| Authorization | The originally revoked key and the first project's key presented to the other project both received HTTP 403. The original scoped credentials still read authorized data. |

The recorded run took **5.317 seconds** from starting the successful restore to the first authenticated HTTP read, including creation of the new volume, archive verification, recovery, promotion and startup of a fresh core. Preparing backup storage, starting the WAL receiver and taking and verifying the base earlier took 4.727 seconds. Source shutdown, the negative trial and traffic routing are outside the restore interval. The preceding application run reached its first verified read in 5.444 seconds. These times apply to the small local dataset on one Docker host. Off-host durability, archive retention and recovery time at production scale need deployment measurements. [Raw result](point-in-time-recovery.json) · [Reproduce the drill](../tests/README.md#named-postgresql-point-in-time-recovery)

## Recover a pinned vault and use its project credentials

The logical backup drill provisioned two projects with distinct synthetic Stripe webhook signing secrets. It rotated the first project's secret before backup. A local signed event authenticated through the webhook HTTP handler in each project. The core ignored this unsubscribed event type after verification, which exercises the project vault resolver and HMAC verifier without a payment or an outbound provider call.

The fixture stopped the source core, removed its master-key volume and took a quiesced cluster dump. Its three test signing values were absent from the SQL file in literal, hex and Base64 form. After stopping the source database, the shipped restore script loaded the dump into a fresh private PostgreSQL cluster.

| Check against the restored cluster | Observed result |
|---|---|
| Start without a master key | The core exited with code 1 and the pinned-key diagnostic before opening its listener. |
| Start with a different valid 32-byte master key | The core exited with the same diagnostic before listening. |
| Start with the separately retained original | A fresh read-only mount contained the recovered key at mode `0400`, readable by UID 65532. The core started and the original project credentials worked. |
| Project secrets | The deployment keys saw exactly the original names, revisions 2 and 1, and modification times. Editors, readers and neighboring deployment keys received six HTTP 403 responses. |
| Decryption through the payment adapter | Both current signatures returned HTTP 200 with status `ignored`. Two other-project signatures, the replaced signing key and two expired signatures received HTTP 400 with `invalid_provider_event`. |
| Application state | The original frozen inventory schema, stock record, related order, field permissions and all 1,048,576 attachment bytes matched. The database and API exposed zero host ports. |

The drill passed twice using independent keys, volumes and projects. Its escrow volume and database ran on one host. Off-host key retention, physical host loss, merchant-side rotation and actual payment processing require separate validation. [Recorded JSON](vault-recovery.json) · [Reproduce the test](../tests/README.md#restore-a-pinned-project-vault) · [Operator procedure](../docs/vault.md#validate-a-recovered-vault)

## Restore a cluster predating a signer revocation

The source ran a frozen inventory project under a root-signed generation-1 policy. It accepted an update from the original signer and retained its idempotent receipt. The cluster dump included that state. After backup, the administrator installed generation 2 and the source refused the retired signer's previously accepted envelope and a pending update.

The recovery process mounted the independently retained generation-2 policy and root public key read-only. SQL inspection confirmed that the restored database contained generation 1. The original reader still retrieved the inventory row and its related order. The existing application and vault recovery checks also passed, including the private field policy and all 1,048,576 attachment bytes.

| Request against the restored instance | Observed result |
|---|---|
| Deploy the old receipt, a pending old-signer update or the new signer's update before reconciliation | All returned HTTP 409 with `trust_reconciliation_required`. The frozen definition stayed at version 2. |
| Try to install a policy with an editor or a project deployment key | Both returned HTTP 403. |
| Reinstall generation 1 or a different root-signed policy at generation 2 as instance administrator | Both returned HTTP 409. The retained generation-2 policy then installed and its digest matched the source receipt. |
| Deploy after reconciliation | The retired signer returned HTTP 403 for a previous receipt and a pending update. The current signer added a resource and advanced the schema to version 3. Replay returned that version without another migration. |
| Advance trust | A root-signed generation 3 installed, the current signer's receipt still replayed and the retired signer remained unauthorized. |

A separate Compose test starts a new database using the optional override. A missing file, missing root or policy signed by another root stopped the process. With valid external files, the core served HTTP, returned 409 on freeze before a policy was installed, and froze the project after the administrator installed the checkpoint.

Two complete restore runs passed using fresh keys and databases. A preliminary restore failed during an overlapping Docker build when free disk space reached 85 MiB. The restore harness did not identify a more specific cause. Old, reproducible NexusCore compiler layers were reclaimed before the succeeding runs. The Docker build now keeps compiled Go packages in a reusable BuildKit cache mount. The drill used one host. Independent custody and freshness of the externally retained files on each production replica remain operator responsibilities. [Recorded checks](signer-trust-recovery.json) · [Run the drill](../tests/README.md#recover-release-trust-after-a-signer-was-retired)

## End-user sessions after logical restore

Two frozen projects had verified accounts, private notes, live sessions and emailed magic links when the source API stopped for a logical backup. Project B was archived in that snapshot. The source then reopened B, signed out A and consumed A's link. The drill used the shipped backup and restore scripts on two private Docker networks. Both APIs listened on container loopback and all four containers had zero published ports.

| Request on the recovered API | Previous restore script (7fcfed1) | Updated restore script |
| --- | --- | --- |
| A's pre-backup session, after its logout on the source | Both profile and owner-only note returned 200 | Both returned 401 |
| A's link consumed after backup, and B's link still pending on the source | Each returned 200 and issued a usable session | Each returned 401 |
| B's pre-backup session after the archived project was reactivated | Profile and note returned 200 | Both returned 401 |
| Fresh password login in each project | Same account and owner-only note returned 200 | Same account and owner-only note returned 200 |

Both recovered definitions matched their frozen snapshots. Each new session was rejected by the other project and by the original installation. The source continued to reject A's cancelled session and spent link and still accepted B's live session and pending link. The historical restore took 5.154 seconds and the updated restore took 5.460 seconds for their respective small two-project dumps. These are individual restore-script timings.

A separate inventory drill seeded the five transient identity tables and four durable credential or accounting records using the repository migrations. The updated script cleared every transient row in both a registered active and an archived database. It preserved the account and password hash, enrolled passkey, federated identity and SMS counter. A same-prefix database outside the registry retained its rows, and a still-provisioning project could lack a database. A missing archived database and a missing required authentication table each produced a nonzero exit and a stopped recovery container.

Running the updated operator scripts against the exact previous core executable also rejected both historical sessions and links while preserving fresh logins and private records. Operators performing a restore should use the new scripts even when retaining the previous API binary. [Previous binary with current scripts](restored-sessions-previous-core.json)

The regular logical recovery drill also reopened a frozen project with its scoped credentials and 1 MiB attachment, enforced vault key pinning and reconciled signed release trust. That rehearsal covered sessions. Later logical restore changes cover [project keys](#service-keys-revoked-or-rotated-after-backup) and [passwords](#bookstore-password-changed-after-backup). The subsequent [passkey rehearsal](#restored-bookstore-passkeys) covers enrolled WebAuthn credentials in logical recovery. Physical restores require independent cutover checks.

[Historical result](restored-sessions-baseline.json) · [Updated result](restored-sessions.json) · [Inventory and failure cases](restored-sessions-inventory.json) · [Reproduction](../tests/README.md#logical-restore-of-sessions-and-pending-sign-ins)

## Named account roles after logical restore

A frozen marketplace had a reviewer and a buyer. A second frozen project had a buyer and was archived when the backup was taken. After the backup the live source reopened that project and revoked the reviewer's access. The reference for each decision was a current read by the source editor. Both rehearsals ran on separate, internal Docker networks and published zero ports.

| Recovered HTTP request | Previous core and scripts (`a3fcc9c`) | Updated restore and core, backup from `a3fcc9c` |
|---|---|---|
| Open the saved profile or data with any of the three historical sessions | 401 | 401 |
| Read pending applications with the reviewer's fresh password session, before editor action | 200 | 403 |
| Read receipts with either buyer's fresh session, before editor action | 200 | 403 |
| Use the same three fresh sessions after dismissing the reviewer's claim and confirming both buyers | Reviewer 403, both buyers 200 | Reviewer 403, both buyers 200 |
| Use either buyer’s session against the other project | 401 | 401 |

The updated editor saw two historical assignments in the shop and one in the neighboring project. Review pages of size one traversed the shop inventory. Each decision emitted an attributed audit event, and a repeated decision left the audit unchanged. The approved buyers could each read only their own released receipt with its permitted fields. Frozen definitions and source sessions and grants matched their expected state after the exercise.

A separate inventory test used synthetic SQL based on the repository migrations to reconstruct pre-membership layouts and previous memberships with no review table. On an archived tenant with both active and pending evidence, the snapshot's active alias superseded an older pending alias for the same account, and a different account's pending decision survived. The runtime could read the historical table, the migration login could read and delete its rows, and an unrelated login had no table privileges. The recovery database stayed stopped when any of three required objects was missing. The cases covered a registered database, a sign-in table and a membership table in a project marked for assigned roles.

The historical restore script took 6.260 seconds for 92,483 bytes. The current script took 5.905 seconds for 92,482 bytes. Each value is one local measurement. Restoring a snapshot supplies no evidence about later revocations. Operators with no independent current record can leave an assignment pending indefinitely. Legacy owner-based access, service keys, passwords, passkeys and physical recovery have independent cutover requirements.

[Historical HTTP result](restored-account-roles-baseline.json) · [Updated HTTP result](restored-account-roles.json) · [Inventory and failure cases](restored-account-roles-inventory.json) · [Reproduction](../tests/README.md#restore-a-named-account-role-after-revocation)

## Service keys revoked or rotated after backup

Two frozen bookstores ran on a private source. After the logical backup, the main store revoked an editor and a reader, and the instance operator rotated its deployment key. The next HTTP request on the source rejected each retired key. The neighboring store was archived in the snapshot. Both recovery modes used a backup taken by the previous core (`15b6bff`). The following are observed HTTP responses after reactivating the neighboring store privately.

| Credential and ordinary request | Previous restore | Current default | Current inventory of five approved keys |
|---|---|---|---|
| Main store’s revoked editor lists project keys | 200 | 403 | 403 |
| Main store’s revoked reader reads books | 200 | 403 | 403 |
| Retired deployment key requests its release API contract | 200 | 403 | 403 |
| Main store’s current catalog key reads published book titles | 200 | 403 | 200 |
| Main store’s current broad reader, omitted from approvals, reads books | 200 | 403 | 403 |
| Neighbor’s approved reader reads its own books after reactivation | 200 | 403 | 200 |
| New reader and deployment key issued on source after backup | 403 | 403 | 403 |

The idempotent project-creation replay returned the historical bootstrap pair with the old scripts. The current restore returned `credentials_available:false` for the main store in both modes. Its definitions remained frozen and the source's key inventory and effective permissions stayed intact. A still-archived neighbor refused reads, and a project editor received 403 in the other project.

While the recovered API had a second internal network, the helper refused issuance before creating a key or delivery file. After disconnecting that extra network, the operator issued a fresh editor for each bookstore from the isolated host. Two competing helper processes for the same store produced one working editor. A retry with its private 0600 delivery file verified the existing key. The editor issued and revoked a catalog-only key over HTTP. After a replacement editor revoked the first, the original receipt could no longer authorize access or reissue that credential. The neighboring project's editor still worked.

The three individual restore-script runs took 7.017 s (89,327 bytes, historical), 7.073 s (89,327 bytes, default), 6.410 s (89,327 bytes, explicit inventory). The APIs and databases published zero ports.

A separate PostgreSQL inventory run loaded 8,192 synthetic keys and a 368,667-byte current inventory. After 4.603 seconds the recovered table contained exactly the 4,096 approved entries, including their original digests. Re-dumping that cluster and restoring it with no inventory yielded zero surviving keys and a different recovery generation. Malformed or duplicate entries stopped before a database was allocated. A mismatched project or role stopped the partial database. The database also stopped when removing the temporary inventory file failed during error handling.

One deployment-specific case remains. A real second-generation `pg_dumpall` recorded an operator-added membership of `pg_read_all_data` with the earlier bootstrap superuser as grantor. PostgreSQL 17 refused to recreate that grant under the fresh cluster identity, and the private recovery database stopped. The normal dedicated-cluster fixture completed its second restore. [Inventory checks and failure results](restored-project-keys-inventory.json)

A snapshot cannot establish which credentials or policy definitions are currently approved. If an independent, current inventory is unavailable, leave historical keys cleared and issue the minimum verified replacements. The operator can ask the running core for `GET /v1/guides/restore-keys` or use the same topic through MCP. This flow applies to the logical restore scripts. For logical password recovery see the bookstore rehearsal below. Physical restores, passkeys and linked external identities require separate cutover checks.

[Historical baseline](restored-project-keys-baseline.json) · [Default restore](restored-project-keys.json) · [Five-key inventory](restored-project-keys-allowlist.json) · [Reproduce the drills](../tests/README.md#restore-project-service-keys-from-a-current-inventory)

## Bookstore password changed after backup

Two frozen book projects contained three verified buyers and owner-scoped receipts. One project was archived at backup time. A buyer reset their password on the source after the backup. Both the previous deployment and the updated recovery used a backup produced by the shipped `7c431fd` binary. Each source and recovery pair ran on isolated Docker networks with zero published ports.

| Ordinary request | Current source | Previous logical restore | Updated logical restore |
|---|---|---|---|
| Changed buyer signs in with the historical password | 401 | 200, then read the private receipt | 401 |
| Changed buyer signs in with the password set on the source after backup | 200 | 401 | 401 |
| Either unaffected buyer signs in with their snapshot password | 200 | 200 | 401 pending independent review |
| Use the changed buyer’s snapshot session | 401 | 401 | 401 |
| Approved buyer sets a fresh password and reads their original receipt | — | — | 200 with the same user and receipt IDs |
| Use that new session on the source or in the other recovered project | — | — | 401 |

The updated API accepted registration, magic-link and recovery requests for held addresses without delivering a message. The offline helper refused a mismatched address and an account from a different project. The host could confirm an account while its project was archived. After reactivation the buyer completed the same public reset flow as the active buyers. Confirmation can be retried while a fresh link is pending or after password setup.

A rejected audit insert left the mailbox on hold, its password empty, all three challenge markers present and zero confirmation events. Two concurrent operator confirmations then both succeeded with one audit event. Retrying after a successful password reset preserved that event count and the user’s session. The previous restore took 6.265 seconds for 89,726 bytes and the updated restore took 6.936 seconds for 89,729 bytes in these individual runs.

An ordinary upgrade against the same database preserved the current password, existing session, frozen definitions and private receipts in two projects. A link issued before the upgrade worked once on its original tenant. The stale password, revoked session and attempts to use either tenant’s session on its neighbor returned 401. [In-place upgrade result](restored-passwords-upgrade.json)

The previous binary on a database recovered by the new scripts sent a registration link and a magic link for a held email. Redemption of each returned 503 `identity_unavailable`. The database retained one original account, zero active email bindings and zero sessions. After confirmation, both stale links returned 401. A fresh reset opened the original buyer’s receipt. Run the current core on every API replica before reopening a recovery.

A separate inventory rehearsal checked 4,099 accounts alongside 8,192 service keys. Both the first and second logical restores retained the exact 4,098 UUID and address pairs and zero live password verifiers. The first restore took 5.051 seconds with 4,096 keys approved. Conflicting bindings in either direction left the partial recovery database stopped. Provisioning and unregistered databases were outside the restore’s tenant scope.

The password rehearsal used a release that still preserved registered passkeys. The subsequent rehearsal below updates that behavior. Phone and federated bindings need their own current authority. A physical recovery replays identity data from WAL. Keep a recovered deployment private until its configured sign-in methods have been reconciled.

[Historical result](restored-passwords-baseline.json) · [Updated result](restored-passwords.json) · [Older API on the updated database](restored-passwords-prior-api.json) · [Inventory results](restored-passwords-inventory.json) · [Reproduction](../tests/README.md#restore-a-bookstore-account-after-a-password-change)

## Restored bookstore passkeys

A Chromium virtual authenticator signed in to a bookstore and read the buyer’s private receipt. After backup the buyer changed their password, which revoked their original passkey on the live source. A neighboring passwordless account had a separate authenticator in a project archived at backup time. The email bindings were held on both restores. All database and API containers in the paired restore tests had zero published ports.

| Ordinary assertion or read | Previous logical restore (`ab12be4`) | Updated logical restore |
|---|---|---|
| Old buyer device signs a fresh challenge on the restored store | 200, then read the private receipt | 401 |
| Old neighbor device signs a fresh challenge after reactivation | 200, then read its own receipt | 401 |
| Previously opened ceremony or device enrolled only on the source after backup | 401 | 401 |
| Newly enrolled device signs in after independent mailbox confirmation and reads the original receipt | 200 in each store | 200 in each store |
| Newly enrolled device attempts to sign in to the other store or to the source | 401 | 401 |

Both runs exercised five distinct credentials in Chromium 156.0.8078.79. On the updated restore the browser produced 21 signed assertions. The passwordless neighbor redeemed a fresh magic link after mailbox confirmation. The link opened the original UUID and receipt and could be used once. That session enrolled a replacement passkey without setting a password. The original source retained the expected current credentials and receipts. The earlier restore took 6.351 seconds for 96,772 bytes. The updated script took 6.738 seconds for 96,625 bytes. Each timing is one local run.

The PostgreSQL inventory test checked exact credential contents on the excluded databases. The active, archived and legacy tenants had zero registered keys after logical restore. The unregistered and incomplete provisioning databases each retained their four test credentials. When an eligible tenant lacked its registration table, the private recovery database stopped.

An in-place core upgrade on the original database retained all 15 previously enrolled devices. A fresh browser signature and both the pre-upgrade and post-upgrade sessions opened the same receipt. A session from the other project returned 401. [Upgrade and enrollment checks](restored-passkeys-upgrade.json)

Restore removes the server’s enrollment record. It does not erase the authenticator on a user’s device. Re-enrollment needs an independently authenticated session on the original UUID. If the account holder has no separately verified sign-in method, leave access on hold. Phone and federated bindings still require an operator to check current authority. Physical database recovery replays the enrollment state at the target WAL position.

[Previous behavior](restored-passkeys-baseline.json) · [Updated behavior](restored-passkeys.json) · [Inventory and failure cases](restored-passkeys-inventory.json) · [Reproduction](../tests/README.md#restore-a-bookstore-after-a-passkey-has-been-revoked)

## SMS usage after a logical restore

Two frozen bookstores each had a limit of two verification starts per database hour. The source issued one SMS for the primary store and archived its neighbor before backup. The backup had one usage row for the primary store and none for its neighbor. After backup both projects exhausted their budgets. The clients used the public `phone_start` endpoint and redeemed permitted challenges through `phone_finish`. For each project the same synthetic Verify service credentials authenticated requests to separate TLS recorders on the two private networks. Their combined send count is independent of the restored database counters. No API, database or recorder published a port.

| Observed in the same hour | Previous API and scripts (`33a363c`) | Updated restore and API | Updated restore with previous API |
|---|---:|---:|---:|
| Source sends, primary / neighbor | 2 / 2 | 2 / 2 | 2 / 2 |
| Additional sends on recovery, primary / neighbor | 1 / 2 | 0 / 0 | 0 / 0 |
| Combined sends, primary / neighbor | 3 / 4 | 2 / 2 | 2 / 2 |
| First recovered `phone_start` in each project | 200 | 429 | 429 |

An empty snapshot ledger does not prove that no messages were sent later. The updated script installs a database trigger on active and archived tenants using a single absolute cutoff from the private database clock after dump replay. When the runtime reserves a quota slot in an hour starting at or before that cutoff, the insert returns no row. The API returns `429 auth_rate_limited` before calling the provider. In this rehearsal the saved primary count stayed at one and the neighbor still had no usage row. The observed source and restored API used the same database hour convention.

In a further step on each disposable recovered project, the runner moved only the stored cutoff and current-hour row, when present, back one hour. Two of three concurrent starts succeeded, a fourth was refused, and each recorder received exactly two sends. The signed-in buyer recovered the same account and private receipt. A session from the other project or cluster was refused. A previously issued source session still opened its original receipt on the source.

A separate inventory test preserved a saved count of 12,001, an archived tenant’s partial count and a legacy tenant with no usage rows. All eligible projects shared the same cutoff. Unregistered and provisioning databases retained their original state. A second restore replaced the cutoff, and separate recoveries with a missing or malformed usage table stopped before serving the database. [Inventory results](restored-sms-budget-inventory.json)

In each recovery configuration a burst of 12 concurrent starts for distinct destinations produced 12 expected 429 responses, zero new provider sends and zero pending challenges after the quota was exhausted or held.

The HTTP real-clock run used runtime login time zone `NXR0:40` on both clusters. The database restored this setting for both tenants. The test waited 100.179 seconds and observed the first eligible database hour start at 2026-11-30T22:40:00+00:00. Each project admitted two starts and refused the third. No fixture code changed the cutoff, clock or usage rows during that transition. A newly authenticated shopper could read the original private receipt. [Timed HTTP result](restored-sms-budget-real-hour.json)

The SQL boundary test ran the existing reservation statement under the tenant runtime role. Ten deterministic assertions covered UTC, Kathmandu, Darwin and both occurrences of 01:00 during the New York autumn clock change. A bucket equal to the cutoff was refused. A separate real-clock check rejected the in-progress bucket and accepted exactly two charges in the new one. [Database boundary cases](restored-sms-budget-boundaries.json)

On an ordinary live database the previous API and the candidate shared one gateway. They raced the last project slot using different phone numbers. Exactly one start succeeded and one returned 429. Both directions of cross-version challenge redemption worked, the active session kept its original private receipt, and the neighboring project kept its own budget. [In-place upgrade control](restored-sms-budget-upgrade.json)

Restore-script times were 5.599 seconds on the earlier scripts, 5.408 seconds with the updated scripts and API, and 7.111 seconds with the updated scripts on the previous API. The respective dump sizes were 92,688, 92,693 and 92,693 bytes. These are single local runs.

For a real cutover, fence every source SMS sender before the restore samples its cutoff and keep it fenced. Verify the database clocks are synchronized. The release tested here (`22db194`) required consistent session time zones. The subsequent tenant migration fixes accounting to UTC across differently configured connections. On physical recovery the database replays the ledger and any existing guard at its WAL position. Confirm actual provider expenditure separately before enabling sends. [Replica results](release.md#one-sms-budget-across-replica-time-zones)

[Previous result](restored-sms-budget-baseline.json) · [Updated result](restored-sms-budget.json) · [Older API with updated restore](restored-sms-budget-previous-api.json) · [Reproduction](../tests/README.md#verification-sms-budget-after-a-logical-restore)

## Restoring a legacy tenant across a UTC hour boundary

Two real logical restores used the previous API (`22db194`) on the source and an updated API on recovery. Source runtime sessions used Asia/Kathmandu. Each snapshot contained one recent charge in a fractional-offset bucket in the first bookstore. Its archived neighbor had no usage row. Before cutover, the stores each sent two messages and the source API stopped. In each isolated run a test-only PostgreSQL trigger delayed processing of the first tenant until just after 2026-12-01T00:00:00+00:00. Both installations sampled their shared cutoff before that instant. The quota tables, database clock and stored cutoff received no test modifications.

| Operator package | Common cutoff (UTC) | Time spent in the test delay | Successful new-hour sends, used store / empty store |
|---|---|---:|---:|
| Intermediate UTC installer (`cfc859a`) | 2026-11-30T23:58:17.013728+00:00 | 103.020 s | 0 / 2 |
| Corrected installer | 2026-11-30T23:58:16.698874+00:00 | 103.206 s | 2 / 2 |

The intermediate installer applied the ordinary upgrade hold to the first store at tenant processing time. Three post-boundary starts returned 429. The corrected installer used the existing source cutoff for a first-time UTC installation. Each restored store admitted two starts and refused a third. The original buyer opened the same private receipt. A separately tested snapshot with a legitimate older UTC hold retained its original value across two restores.

An independent database-only comparison moved only the shared cutoff sample to one microsecond before a UTC boundary. Both operator packages preserved the 12,001-message fractional-offset row during restoration. With a one-send cap in the following hour the intermediate operator admitted zero of two reservations and the corrected operator admitted one. This comparison used the old runtime role and SQL without contacting a messaging gateway.

In a normal restore completed before the boundary, the real PostgreSQL clock advanced while the recovered client waited 2406.462 seconds. Both stores returned 429 before the change, then each sent two messages and refused the third. The cutoff stayed fixed. [Full observations](sms-replica-quotas.json) · [Reproduction](../tests/README.md#a-legacy-tenant-restored-across-a-utc-boundary)
