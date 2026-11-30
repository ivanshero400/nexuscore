# Back up and recover a self-hosted instance

Use a dedicated PostgreSQL 17 cluster for NexusCore. The backup includes the control database, tenant databases, rows, schema history, grants, PostgreSQL roles and password hashes. Treat the SQL file as a secret. Store it encrypted, with its recovery credentials held separately. Keep an independent copy of deployment configuration, public verification keys, admin credentials and integration secrets in your managed secret storage. Keep private release-signing keys with the offline signing operator.

## Take a backup

On the Linux Compose host, stop API and worker services and pause any other database writers for the whole dump. PostgreSQL takes one snapshot per database during a cluster dump. Quiescing all writers keeps the project registry, credentials and project databases consistent.

From the deployment directory, with Docker Compose pointed at the active project, run the script with a fresh destination path in a protected directory. The parent directory must exist. The default service is `db`. Set `NEXUS_DB_SERVICE` when your Compose file uses another name.

```sh
install -d -m 700 "$HOME/nexus-backups"
./ops/backup.sh "$HOME/nexus-backups/cluster-$(date -u +%Y%m%dT%H%M%SZ).sql"
```

The script runs the container's own `pg_dumpall`, publishes the complete output with mode 0600 and refuses to replace an existing file. Restart the paused writers after a successful backup or resolve any reported failure before retrying. Record a SHA-256 digest in your separately protected backup inventory and verify it after transfer. The script assumes the standard PostgreSQL image configuration permits local socket access for the container's OS postgres account.

## Restore to a fresh volume

Use the trusted SQL file produced by the backup script. PostgreSQL cluster dumps can execute commands as the restoration account. The following workflow requires Docker Compose, OpenSSL and the PostgreSQL 17 Alpine image used by the distribution.

```sh
./ops/restore.sh "$HOME/nexus-backups/cluster-YYYYMMDDTHHMMSSZ.sql"
```

The default control database name is `nexus`. If the source deployment uses another name, set `NEXUS_RESTORE_CONTROL_DB` to its exact name when you run the command. The restore uses the project registry in that database to locate the tenant databases.

Each run allocates a new Compose project and named data volume. Its dedicated internal network has no published host port. The script prints the project and volume names, replays the dump with error-stop enabled and disables login for the temporary bootstrap role. The original instance stays online during this rehearsal. On failure the new database stops and its partial volume is identified in the output.

Validate the recovered cluster locally before switching traffic. Copy the printed recovery project name into `recovery_project`. Set `db_admin` and `control_db` to the superuser and control database used by the original deployment.

```sh
recovery_container=$(docker ps -q --filter "label=com.docker.compose.project=$recovery_project")
docker exec --user postgres -e "PGDATABASE=$control_db" "$recovery_container" psql -X -v ON_ERROR_STOP=1 \
  -h /var/run/postgresql -U "$db_admin" -c 'SELECT id,status FROM nexus_control.projects ORDER BY id'
```

Read a representative tenant table and exercise a project API key against an isolated API instance. Inspect version history and the active schema. Test the recovered instance with external side effects disabled. For cutover, stop writers and the recovery database, point a dedicated deployment's database volume declaration at the recovered named volume using Compose `external: true` and `name`, restore its configuration and start it. Only one PostgreSQL process may mount a data volume at a time. Preserve the previous volume for recovery. Restore rewinds database state to the recorded snapshot. Reconcile any external payments, messages or other side effects separately before resuming integrations.

### End-user access after logical restore

Run the current `ops/restore.sh` with the recovered API offline. Before it reports success, the script invalidates restored end-user sessions and pending authentication flows and moves named account role assignments in active and archived projects into review. Users sign in again or restart email, SMS, OAuth or passkey verification. In a project using `assigned_role`, a new session can read its profile while its role grant is on hold.

Use a current core on every recovery replica before reviewing roles. An older restore script or a direct SQL replay can leave snapshot assignments active. An older API can lack the review endpoint or change a membership without recording the review decision. Keep the recovered API and workers private throughout reconciliation.

1. Compare the recovered project registry with the current inventory held outside the backup. Include archived projects. Keep them archived until review or activate them privately with the instance administrator, review their assignments with the project editor and return them to their intended status before opening traffic.
2. With the project editor key, request `GET /v1/projects/{id}/role-reviews?limit=25`. Each item contains a user UUID and its historical role. Pass each non-null `next_cursor` as `after` for the next page. For an individual user, `GET /v1/projects/{id}/users/{user}/role` returns `role:null` and the optional `pending_restore_role` while the grant is on hold.
3. Check each user against an independently retained **current** authorization record, including the meaning of the installed policy. With the editor key, `PUT /v1/projects/{id}/users/{user}/role` with the currently approved alias (for example `{"role":"buyer"}`). Use `DELETE` on the same path to dismiss a historical grant or withdraw an active grant. Each decision clears that user's pending entry. An unresolved grant stays on hold. Reconcile current grants created after the snapshot separately. The queue contains only historical assignments and offers individual review. [Account role requests](account-roles.md)
4. Reconcile password changes, enrolled passkeys, linked identities and project/service keys against current records. These credentials retain their snapshot values. Complete a new password reset or reapply later credential removals and rotations as appropriate before admitting users. Keep affected projects isolated while current account identity or credential authorization is unresolved.
5. Use a dedicated private test account. A pre-backup session should receive HTTP 401 with `invalid_credentials` from both `auth/me` and a previously readable record. Sign in again with a reconciled credential and verify the user ID. For assigned-role projects, check that the new session cannot read the record until an editor grants an appropriate role, then verify the expected projection. In a legacy owner-only project, check a record owned by the account.

Fetch the recovery recipe directly with `GET /v1/guides/backup-recovery` or call the MCP `guide` tool with `{"topic":"backup-recovery"}`. Physical point-in-time recovery and standby promotion recover memberships, sessions and pending authentication flows at the chosen WAL position. Review their current authority separately before allowing client access.

## Verified recovery drill

A local Docker drill created a dedicated PostgreSQL 17 Alpine source cluster containing a database, a login role, a table, a row and a SELECT grant. The backup had mode 0600, and a second backup to the same path failed with the original digest intact. A separate fresh volume accepted the restore. The restored login could read its granted row, the original administrator password authenticated over TCP, the temporary bootstrap role had login disabled and no password, and the recovery container had zero published ports.

Installations using the vault must retain the original master key separately. Record the current signer-trust generation and revoked signers outside the cluster; after restoring an old backup, reconcile it against that inventory before permitting deployments. Restore external provider configurations and recheck queued third-party side effects against provider records before resuming workers.

The full application drill in `tests/recovery.py` exercises the original project credentials, frozen schema, related rows and attachment through a rebuilt core connected only to the restored cluster. [Recorded verification](../reports/recovery.md)

For root-managed releases, configure the signed trust checkpoint on every recovered core before admitting deployment traffic. This lets the API keep serving tenant data while it waits for the stored policy to reach the independently retained generation. [Configure the trust checkpoint](releases.md#keep-a-signed-trust-checkpoint-outside-postgresql)

## Physical standby promotion

For a deployment that needs acknowledged writes to survive primary loss, the tested PostgreSQL setup used a designated synchronous standby and `synchronous_commit=remote_apply`. This makes a commit wait for the standby to apply the change. Loss of the designated standby can therefore stall writes. Monitor the actual sender, its `sync_state`, and replay progress.

Fence the old primary before promotion so only one server accepts writes. Route NexusCore to the promoted primary and verify readiness plus an authenticated read of a known tenant record. The drill started a fresh core with the original admin credential and release trust. A deployment using a vault must also supply its original vault key. Restore standby coverage after promotion and retain independent backups for historical recovery. [Test procedure and measured recovery](../reports/recovery.md#physical-postgresql-standby-promotion)

## Recover to a named point before a change

Use PostgreSQL physical backups and continuous write-ahead log (WAL) archiving when you need to undo a change committed after the last full backup. A named restore point applies to the entire PostgreSQL cluster, including the control database and every tenant. For a request affecting one tenant, first recover the cluster privately and assess which data to transfer back.

1. Retain a completed physical base backup taken before the intended point. Verify its manifest with `pg_verifybackup`. Keep an uninterrupted WAL sequence from that backup through the target, including timeline history across promotions. Store the backup and archive encrypted in an independent failure domain, restrict access and monitor both receiver progress and available disk. The SQL dump produced by `ops/backup.sh` serves the separate logical restore procedure above.
2. Quiesce the application operations that define your business boundary. After their commits and before the change, use an authorized PostgreSQL operator connection to run `SELECT pg_create_restore_point('before_catalog_import_20261130_01');`. Choose a unique name for each operation. Record the returned LSN, name, time, cluster system identifier, source timeline and base-backup identity outside the database. A restore point records a position in WAL. Confirm the segment containing the point has reached the protected archive before relying on it.
3. Recover into a fresh data directory with a compatible PostgreSQL major version, platform and extensions. Keep the original data and archive intact. Supply the verified base backup and read-only access to its WAL, configure the site's `restore_command`, set `recovery_target_timeline` to the recorded timeline, `recovery_target_name` to the exact name and `recovery_target_action` to `promote`. Create `recovery.signal` and start PostgreSQL privately. Verify the recovery log names the requested point, `pg_is_in_recovery()` is false after promotion, and the system identifier matches on the new timeline. If WAL ends before the target, PostgreSQL fails startup. Preserve the evidence and locate the missing history.
4. Keep traffic and workers fenced. Start a private core with the separately preserved deployment keys. Use the original scoped credentials to verify expected rows, a known file, frozen schema and a known post-target change that should be absent. Reconcile later key revocations, signer trust, payment events, sent messages and remote files with external records. Fence the previous writer before switching traffic, then establish backups and WAL archiving for the new timeline.

The disposable rehearsal includes a missing-target trial and verifies both projects through HTTP. [Reproduce the rehearsal](../tests/README.md#named-postgresql-point-in-time-recovery)
