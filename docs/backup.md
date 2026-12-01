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

On a recovered cluster the restore script disables the temporary bootstrap login. For subsequent backups, select a current PostgreSQL operator role that can log in over the local socket and dump all databases, roles and password hashes. For example, when the restored operator role is named `postgres`, run `NEXUS_BACKUP_USER=postgres ops/backup.sh /private/backups/after-recovery.sql`. The default uses the database container's configured bootstrap role. The override accepts an ordinary role name of up to 63 characters beginning with a letter or underscore, followed by letters, digits, underscores, dots or hyphens.

## Restore to a fresh volume

Use the trusted SQL file produced by the backup script. PostgreSQL cluster dumps can execute commands as the restoration account. The following workflow requires Docker Compose, OpenSSL and the PostgreSQL 17 Alpine image used by the distribution. With the inventory variable unset, the script removes every saved project bearer key from the recovered control database, including editor and deployment keys in archived projects. To retain specific approved keys, prepare the inventory below before running the restore.

```sh
unset NEXUS_RESTORE_KEY_INVENTORY
./ops/restore.sh "$HOME/nexus-backups/cluster-YYYYMMDDTHHMMSSZ.sql"
```

The default control database name is `nexus`. If the source deployment uses another name, set `NEXUS_RESTORE_CONTROL_DB` to its exact name when you run the command. The restore uses the project registry in that database to locate the tenant databases.

Each run allocates a new Compose project and named data volume. Its dedicated internal network has no published host port. The script prints the project and volume names, replays the dump with error-stop enabled and disables login for the temporary bootstrap role. The original instance stays online during this rehearsal. On failure the new database stops and its partial volume is identified in the output.

A PostgreSQL 17 cluster with operator-managed global role memberships can need a separate recovery procedure. For example, a dump can record the source bootstrap account as the grantor of `pg_read_all_data`. A fresh cluster has a different bootstrap identity, so PostgreSQL may reject that grant during replay and the recovery database stops. Keep the source and dump intact. Have the PostgreSQL operator verify the grantor and its grant options in an isolated recovery before cutover. [PostgreSQL GRANT](https://www.postgresql.org/docs/17/sql-grant.html)

Validate the recovered cluster locally before switching traffic. Copy the printed recovery project name into `recovery_project`. Set `db_admin` and `control_db` to the superuser and control database used by the original deployment.

```sh
recovery_container=$(docker ps -q --filter "label=com.docker.compose.project=$recovery_project")
docker exec --user postgres -e "PGDATABASE=$control_db" "$recovery_container" psql -X -v ON_ERROR_STOP=1 \
  -h /var/run/postgresql -U "$db_admin" -c 'SELECT id,status FROM nexus_control.projects ORDER BY id'
```

Establish an editor for the recovered project using the procedure below. Read a representative tenant table with an approved, scoped key on the isolated API instance. Inspect version history and the active schema. Test the recovered instance with external side effects disabled. For cutover, stop writers and the recovery database, point a dedicated deployment's database volume declaration at the recovered named volume using Compose `external: true` and `name`, restore its configuration and start it. Only one PostgreSQL process may mount a data volume at a time. Preserve the previous volume for recovery. Restore rewinds database state to the recorded snapshot. Reconcile any external payments, messages or other side effects separately before resuming integrations.

### Project service keys after logical restore

**Choose which credentials can carry over.** The default clears all saved project keys. When continuity is necessary, prepare a fresh JSON inventory on the operator host. Use the source editor's `GET /v1/projects/{id}/keys` or an independently maintained current authorization record. Include only keys approved for use at cutover whose project, key ID and role also existed at backup time. Check the scope of any named policy against the recovered definition. For an archived project with uncertain approval records, omit its keys.

For example, to retain one approved reader, store the following shape in the inventory file, substituting the real IDs. Each ID is 24 lowercase hexadecimal characters.

```json
{
  "version": 1,
  "keys": [
    {"project_id": "0123456789abcdef01234567", "id": "abcdef0123456789abcdef01", "role": "reader"}
  ]
}
```

Keep the inventory outside the backup in an operator-controlled directory. Protect the file and its parent directories against replacement by other users. Use a regular UTF-8 file directly at the supplied path, up to 1 MiB, owned by the operator or root, with group and other write permissions disabled. Mode 0600 works. The input takes only the three metadata fields shown for each key. Wildcards, duplicate key IDs and extra fields are rejected. An empty list retains zero project keys. Supplying an inventory requires Python 3.

```sh
NEXUS_RESTORE_KEY_INVENTORY="$HOME/nexus-approvals/current-project-keys.json" \
  ./ops/restore.sh "$HOME/nexus-backups/cluster-YYYYMMDDTHHMMSSZ.sql"
```

An unknown ID, a different project or a different role causes the restore to fail. Omit revoked keys and keys created after backup. Issue new credentials for still-approved integrations whose current credential did not exist in the dump. Review the inventory again if permissions changed between preparing it and switching traffic. Possession of an ID or an old bearer in a backup supplies no current approval.

**Recover the first editor.** If a project has no editor after a successful restore, use the Python 3 helper on the Linux recovery host through its local Docker socket before cutover. It checks the isolated recovery generation and project and requires an existing active or archived project with zero editor keys. The helper checks the recovery database and its current network peers for additional networks and published ports. Keep traffic fenced and the Docker network configuration stable during issuance. Use the Compose name printed by `restore.sh`, the 24-character project ID and a fresh path in an operator-owned directory protected against other writers.

```sh
install -d -m 700 "$HOME/nexus-recovery-secrets"
./ops/recover-editor.sh "$recovery_project" "$project_id" "$HOME/nexus-recovery-secrets/$project_id.json"
```

For a custom control database or source PostgreSQL superuser, supply `NEXUS_RESTORE_CONTROL_DB` or `NEXUS_RECOVERY_DB_USER` respectively. Their defaults are `nexus` and `postgres`. The helper writes the new bearer to a mode 0600 JSON file in the `key` field. Transfer it through your secret store. An interruption can leave an owner-only staging file in that directory. Protect every file there as secret material and use the named receipt to verify issuance. Repeating the same command with that exact file verifies the stored credential. If issuance was interrupted, wait for that attempt to finish and retry the same path. If verification reports that its key is absent and the project still has zero editors, use a fresh path. Issuing a key for an archived project leaves it archived.

**Verify access privately.** Once an active project has a retained or fresh editor, list the surviving metadata with `GET /v1/projects/{id}/keys`. Use the editor to issue each approved application or worker key via `POST /v1/projects/{id}/keys` with a body such as `{"role":"reader"}`. To issue or rotate the project's deployment credential, the instance administrator calls `POST /v1/projects/{id}/deployment-key` on the active project. That operation replaces its existing deployment credential. Keep secret-bearing responses inside trusted operator tooling. Check that a revoked key receives HTTP 403 on its previously authorized route and that an approved reader sees only expected records. Verify worker credentials before resuming jobs.

### End-user access after logical restore

Run the current `ops/restore.sh` with the recovered API offline. Before it reports success, the script invalidates restored end-user sessions and pending authentication flows and moves named account role assignments in active and archived projects into review. The script also removes every enrolled passkey from those projects, clears password hashes and salts, and holds each snapshot email address against its original user UUID. Accounts retain their UUIDs and ownership of existing rows. In a project using `assigned_role`, a new session can read its profile while its role grant is on hold.

Use a current core on every recovery replica before reviewing roles. An older restore script or a direct SQL replay can leave snapshot assignments active. An older API can lack the review endpoint or change a membership without recording the review decision. Keep the recovered API and workers private throughout reconciliation.

1. Compare the recovered project registry with the current inventory held outside the backup. Include archived projects. Keep them archived until review or activate them privately with the instance administrator, review their assignments with the project editor and return them to their intended status before opening traffic.
2. With the project editor key, request `GET /v1/projects/{id}/role-reviews?limit=25`. Each item contains a user UUID and its historical role. Pass each non-null `next_cursor` as `after` for the next page. For an individual user, `GET /v1/projects/{id}/users/{user}/role` returns `role:null` and the optional `pending_restore_role` while the grant is on hold.
3. Check each user against an independently retained **current** authorization record, including the meaning of the installed policy. With the editor key, `PUT /v1/projects/{id}/users/{user}/role` with the currently approved alias (for example `{"role":"buyer"}`). Use `DELETE` on the same path to dismiss a historical grant or withdraw an active grant. Each decision clears that user's pending entry. An unresolved grant stays on hold. Reconcile current grants created after the snapshot separately. The queue contains only historical assignments and offers individual review. [Account role requests](account-roles.md)
4. Follow the email recovery and passkey enrollment procedures below. Review phone and federated identity bindings against current records and reapply later removals. These bindings can still authenticate a user while their email is held. Keep affected projects private while identity or credential authority remains unresolved.
5. Use a dedicated private test account. A pre-backup session should receive HTTP 401 with `invalid_credentials` from both `auth/me` and a previously readable record. Sign in again with a reconciled credential and verify the user ID. For assigned-role projects, check that the new session cannot read the record until an editor grants an appropriate role, then verify the expected projection. In a legacy owner-only project, check a record owned by the account.

Fetch the recovery recipe directly with `GET /v1/guides/backup-recovery` or call the MCP `guide` tool with `{"topic":"backup-recovery"}`. Physical point-in-time recovery and standby promotion recover project keys, memberships, passwords, enrolled passkeys, email bindings, sessions and pending authentication flows at the chosen WAL position. Validate current key and user authority independently before allowing client access. The key inventory and first-editor helper above apply to the scripted logical restore.

### Restore email and password access

On a restored project, the snapshot password fails at `POST /v1/projects/{id}/auth/login`. On the current core, well-formed registration, magic-link and recovery requests for a held address within the usual rate limits receive the standard `{"accepted":true}` and generate no email challenge.

An older API connected to the recovered database can still send registration and magic links. While the address is held, PostgreSQL rejects attempts to bind it to an account, so redeeming either link cannot grant a session. Before confirming any address, take older API replicas offline and use the current core for cutover. The confirmation helper deletes the address’s outstanding challenges in the same transaction that releases it. The account holder then requests a fresh link.

1. Obtain current independent evidence of the mailbox approved for the original account. Check the 24-character project ID, the user's UUID and the exact current address together using an identity inventory maintained outside the snapshot. If there is no binding, the evidence is uncertain or the authorized mailbox changed, leave the address on hold.
2. On the private recovery host, keep the recovered cluster and its network peers isolated. Place the approved canonical lowercase printable ASCII address on one line in an operator-only file. Run the command below from the source checkout with the recovery Compose name printed by `restore.sh`. For a custom source superuser or control database, set `NEXUS_RECOVERY_DB_USER` or `NEXUS_RESTORE_CONTROL_DB`. The command also accepts archived projects without activating them.

   ```sh
   python3 -I ops/confirm-recovery-email.py "$recovery_project" "$project_id" "$user_uuid" < approved-email.txt
   ```

3. Once the address is confirmed and the project is active, have the account holder request a fresh link via `POST /v1/projects/{id}/auth/recover` with `{"email":"<confirmed mailbox>"}`. In the trusted client, submit `{"token":"<fresh token>","password":"<new password>"}` to `POST /v1/projects/{id}/auth/verify`. The response provides a session. A successful password reset revokes the account’s earlier sessions, enrolled passkeys and other pending email challenges. Keep addresses, passwords, link tokens and session bearers out of logs, prompts and command arguments.
4. With that session, call `GET /v1/projects/{id}/auth/me` and compare `id` with the original UUID. Check a known owned record after any required role review. Repeating the private confirmation for the same restored binding preserves the new password.

Fetch request shapes and the recovery guidance with `GET /v1/guides/restore-passwords` or the MCP `guide` tool with `{"topic":"restore-passwords"}`.

### Enroll a new passkey after logical restore

`ops/restore.sh` clears the recovered server’s WebAuthn registrations even for accounts whose keys were still valid on the source. The old credential can remain visible in a browser or authenticator, but its signature cannot start a session on the restored project. Routine core restarts and upgrades preserve existing registrations.

1. Reauthenticate the original account through a method whose current authority has been independently verified. For a held mailbox, first have the operator confirm the current binding above. A passwordless user can then call `POST /v1/projects/{id}/auth/magic` with their email and `POST /v1/projects/{id}/auth/verify` with the freshly delivered token. Check the original UUID with `GET /v1/projects/{id}/auth/me` before enrolling the new device. If no approved sign-in method is available, leave enrollment pending.
2. On an active project with a configured passkey origin, enroll a new credential in the trusted application using the same user session, issued within the last five minutes, for both registration requests. Fetch the browser and HTTP steps at `GET /v1/projects/{id}/auth/instructions?method=passkeys`. [WebAuthn registration and login](auth.md#passkeys)
3. Verify the new credential by starting a separate passkey login, then check the account UUID and a permitted record with the resulting session. The local Chromium acceptance drill in `tests/run_restored_passkeys.py` exercises old and freshly enrolled credentials on isolated project databases using virtual authenticators.

### SMS send budget after logical restore

Fence every source process that can start SMS verification **before starting** `ops/restore.sh`. Keep those writers fenced through cutover and route subsequent sends only to the recovered instance. A snapshot can predate sends already accepted by the provider.

After replaying the dump and before processing individual tenants, the script records one cutoff instant shared by active and archived projects, including those with no previous SMS usage. PostgreSQL refuses a new SMS reservation whenever the project's UTC quota hour began at or before that instant, regardless of how much allowance was left in the snapshot. A valid `POST /v1/projects/{id}/auth/phone_start` on a configured active project then returns HTTP 429 with `auth_rate_limited` before contacting the provider. PostgreSQL enforces this restriction even for older cores and leaves the snapshot usage count intact. The updated restore script installs UTC accounting on each recovered project, including backups taken before UTC accounting was introduced. Each replica shares the ordinary project limit starting at the first UTC hour strictly after the cutoff. For example, a cutoff of 12:45 UTC holds sends until 13:00 UTC, including when a replica uses the Kathmandu time zone.

If a large restore begins before a UTC boundary and finishes after it, a legacy tenant installing UTC accounting for the first time can use the new UTC allowance as soon as the restored installation is available. All tenants use the cutoff recorded after replay. A tenant that already had a UTC upgrade hold in the snapshot retains its original hold.

Discard any pre-restore SMS challenge. After the boundary, start again with `{"phone":"<E.164 number>"}`, then submit the new challenge and the user’s code to `POST /v1/projects/{id}/auth/phone_finish`. Independently verify the original phone identity binding before reopening access. For a local drill, configure a private test gateway with outbound traffic disabled and check its accepted-send count across the boundary. The public phone method guide gives the request sequence at `GET /v1/projects/{id}/auth/instructions?method=phone`.

The budget counts requests when PostgreSQL reserves a send. The provider can accept or deliver a message later. Let in-flight source requests finish or reconcile their status with the provider before switching traffic. Check that the source and recovery database clocks agree before cutover. A later logical restore sets a new cutoff. Once the project uses UTC accounting, ordinary restarts preserve the stored quota. Physical recovery or standby promotion replays quota state from WAL and sets no new cutoff. Reconcile actual sends since the selected recovery position using independent gateway records before enabling SMS on a physically recovered instance. For a first upgrade from local-hour accounting, follow the project migration procedure. [Phone and quota upgrades](auth.md#phone)

## Verified recovery drill

A local Docker drill created a dedicated PostgreSQL 17 Alpine source cluster containing a database, a login role, a table, a row and a SELECT grant. The backup had mode 0600, and a second backup to the same path failed with the original digest intact. A separate fresh volume accepted the restore. The restored login could read its granted row, the original administrator password authenticated over TCP, the temporary bootstrap role had login disabled and no password, and the recovery container had zero published ports.

Installations using the vault must retain the original master key separately. Record the current signer-trust generation and revoked signers outside the cluster; after restoring an old backup, reconcile it against that inventory before permitting deployments. Restore external provider configurations and recheck queued third-party side effects against provider records before resuming workers.

The full application drill in `tests/recovery.py` exercises approved project credentials, frozen schema, related rows and attachment through a rebuilt core connected only to the restored cluster. [Recorded verification](../reports/recovery.md)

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

## Restore a source after an inventory handoff

Keep every active generated `handoff.json` in the operator's current deployment inventory outside source backups. Use the trusted receipt for one project, or a nonempty JSON array of current receipts for multiple projects. A receipt records the project, definition, generation, random acquisition ID, dataset ID and seed SHA-256. Protect its provenance and check the downloaded seed against the release manifest separately.

```sh
NEXUS_RESTORE_HANDOFF_FILE=/secure/current/handoff.json ./ops/restore.sh /secure/backups/cluster.sql
```

The restore checks every listed project against the recovered production definition, active acquisition, declared resource tables and enabled database write guards. Verification occurs in the private recovery cluster before service keys are retained. A missing or mismatched handoff leaves that cluster stopped. Two branches independently acquired after restoring the same backup can have the same generation and definition. Each acquisition has its own random ID. A copy of a backup taken during the original acquisition retains its ID and remains fenced.

After a guarded signed update, keep the successor's v2 `handoff.json` from the authenticated export. Restore compares its predecessor and current acquisition with the restored transition record, the committed signed manifest receipt and the two stored definition revisions. Use the current receipt with a backup taken after that transition. If the source backup predates the update, keep it isolated while reconciling its authority with the independently operating destination. [Updating the export](standalone-inventory.md#sign-an-update-while-laravel-owns-the-ledger)

The operator chooses the complete list of current handoffs. Omitting a project leaves its write authority at the state captured in the backup. Keep physical recoveries and other copies isolated until their authority is reconciled. Before routing writes, check which instance currently owns sales. If a destination has accepted orders, recover that destination’s ledger and receipts from its own history. The source backup covers the native project.
