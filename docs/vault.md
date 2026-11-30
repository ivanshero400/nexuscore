# Project credential vault

The core stores project credentials in its control database. Each write uses AES-256-GCM with a fresh random nonce. Authenticated data covers the project ID, credential name and revision. The HTTP API returns names and modification metadata. Runtime adapters resolve values within the authenticated project.

### Master key

Use a dedicated regular file, readable only by the core process. The file contains 64 hexadecimal characters. If your installation did not generate a key, create one in a new private location and configure `NEXUS_VAULT_KEY_FILE` to its path within the core process.

```sh
install -d -m 700 ./private-vault
(umask 077; set -C; openssl rand -hex 32 > ./private-vault/master.key)
```

Mount the file read-only for a container and ensure its process user can read it. Preserve a protected offline copy independently of PostgreSQL backups. Initial startup pins a key verifier to the database. Once pinned, startup requires the same master key after restores and restarts. Keep separate keys for independent installations. Loss of the master key prevents decryption. The current implementation supports rotation of provider credentials through the API. Changing the master encryption key requires a separately implemented re-encryption migration.

### Project API

Use the project's deploy credential. Send secrets from a trusted operator process over TLS. The supported credential names are `PAYPAL_CLIENT_ID`, `PAYPAL_CLIENT_SECRET`, `PAYPAL_WEBHOOK_ID`, `STRIPE_KEY` and `STRIPE_WEBHOOK_SECRET`. Deployment mode and redirect URLs are operator settings.

| Request | Action |
| --- | --- |
| GET /v1/projects/{id}/secrets | Lists names, revisions and update times. |
| PUT /v1/projects/{id}/secrets/{name} | Accepts a JSON object with one `value` string. Creates or replaces the value and returns metadata. |
| DELETE /v1/projects/{id}/secrets/{name} | Removes the stored value. |

The adapter checks the vault before looking for an environment credential for that project. A vault integrity or database error fails the call. Removing a vault entry allows an existing environment fallback to take effect. To revoke a provider credential, also revoke it at the provider and remove any environment fallback. Each successful change records the project, actor credential ID, name and action in the control audit table. Secret values stay out of exported project definitions, responses and audit rows.

### Compose installation

On a fresh instance, after `ops/init.sh`, run the command below once to create a private master key. Restore an existing installation's original key before starting its restored control database.

```sh
(umask 077; set -C; openssl rand -hex 32 > .nexus/vault.key)
docker compose -f compose.yaml -f compose.vault.yaml up -d --wait
```

The one-shot initialization container copies the key into a private volume readable by the kernel's UID. The kernel container mounts that volume read-only. Continue using both Compose files on later starts. Keep an independent offline copy of the master key. A cluster dump contains the encrypted values and pinned key verifier.


### Validate a recovered vault

Mount the independently retained original master key before starting the restored core. If startup reports that the control database is pinned to a different or missing key, correct the mount and restart. A new random master key cannot open that vault. The service checks this before opening its HTTP listener.

Once healthy, use the original project deployment credential to request `GET /v1/projects/{id}/secrets`. Compare names, revisions and modification times against your protected deployment inventory. To check decryption, exercise the intended integration using a controlled test event and its trusted provider-side credential. A metadata read alone does not exercise decryption. Verify rotations that occurred after the backup with the provider before restarting callbacks or workers.

The private drill uses two synthetic webhook credentials and independent key storage on one Docker host. [Reproduce the drill](../tests/README.md#restore-a-pinned-project-vault)
