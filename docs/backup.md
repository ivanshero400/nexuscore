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

Each run allocates a new Compose project and named data volume. Its dedicated internal network has no published host port. The script prints the project and volume names, replays the dump with error-stop enabled and disables login for the temporary bootstrap role. The original instance stays online during this rehearsal. On failure the new database stops and its partial volume is identified in the output.

Validate the recovered cluster locally before switching traffic. Copy the printed recovery project name into `recovery_project`. Set `db_admin` and `control_db` to the superuser and control database used by the original deployment.

```sh
recovery_container=$(docker ps -q --filter "label=com.docker.compose.project=$recovery_project")
docker exec --user postgres "$recovery_container" psql -X -v ON_ERROR_STOP=1 \
  -U "$db_admin" -d "$control_db" -c 'SELECT id,status FROM nexus_control.projects ORDER BY id'
```

Read a representative tenant table and exercise a project API key against an isolated API instance. Inspect version history and the active schema. Test the recovered instance with external side effects disabled. For cutover, stop writers and the recovery database, point a dedicated deployment's database volume declaration at the recovered named volume using Compose `external: true` and `name`, restore its configuration and start it. Only one PostgreSQL process may mount a data volume at a time. Preserve the previous volume for recovery. Restore rewinds database state to the recorded snapshot. Reconcile any external payments, messages or other side effects separately before resuming integrations.

## Verified recovery drill

A local Docker drill created a dedicated PostgreSQL 17 Alpine source cluster containing a database, a login role, a table, a row and a SELECT grant. The backup had mode 0600, and a second backup to the same path failed with the original digest intact. A separate fresh volume accepted the restore. The restored login could read its granted row, the original administrator password authenticated over TCP, the temporary bootstrap role had login disabled and no password, and the recovery container had zero published ports.

Installations using the vault must retain the original master key separately. Record the current signer-trust generation and revoked signers outside the cluster; after restoring an old backup, reconcile it against that inventory before permitting deployments. Restore external provider configurations and recheck queued third-party side effects against provider records before resuming workers.

The full application drill in `tests/recovery.py` exercises the original project credentials, frozen schema, related rows and attachment through a rebuilt core connected only to the restored cluster. [Recorded verification](../reports/recovery.md)

## Physical standby promotion

For a deployment that needs acknowledged writes to survive primary loss, the tested PostgreSQL setup used a designated synchronous standby and `synchronous_commit=remote_apply`. This makes a commit wait for the standby to apply the change. Loss of the designated standby can therefore stall writes. Monitor the actual sender, its `sync_state`, and replay progress.

Fence the old primary before promotion so only one server accepts writes. Route NexusCore to the promoted primary and verify readiness plus an authenticated read of a known tenant record. The drill started a fresh core with the original admin credential and release trust. A deployment using a vault must also supply its original vault key. Restore standby coverage after promotion and retain independent backups for historical recovery. [Test procedure and measured recovery](../reports/recovery.md#physical-postgresql-standby-promotion)
