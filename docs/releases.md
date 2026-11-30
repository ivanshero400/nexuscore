# Signed project updates

A production release replaces one project's schema definition. The offline signer approves the complete definition, target project, environment, expected current version and digest, and expiration in a single signature. Keep the private key on the operator's signing machine. Install only its public key on the server. Anyone with the private key can sign release definitions for the projects that trust its public key.

## Prepare the signing machine

From the repository root, build the signing program and generate a key pair in a private directory outside the source checkout.

```sh
install -d -m 700 "$HOME/.local/share/nexuscore-signer"
signer_dir="$HOME/.local/share/nexuscore-signer"
go build -o "$signer_dir/nexus-sign" ./cmd/nexus-sign
"$signer_dir/nexus-sign" keygen -private "$signer_dir/release.key" -public "$signer_dir/release.pub"
```

Both files contain standard padded base64 text and a final newline. The public key decodes to 32 bytes. The private key decodes to 64 bytes and is created with mode 0600. Both commands require fresh output paths. Back up the private key in protected storage.

## Build an update

On the development instance, prepare and dry-run the complete proposed definition. Retrieve the **destination production project's** id, current version and digest from its schema endpoint. The project id can differ between development and production. Copy the reviewed definition to the signing machine. The example uses the bundled store definition and builds a manifest valid for one hour. Set `PROJECT_ID`, `BASE_VERSION` and `BASE_DIGEST` to the destination values. For version zero use an empty digest. For every later version use the reported 64-character lowercase digest. Run this command from the checkout root.

```sh
python3 - "$PROJECT_ID" "$BASE_VERSION" "$BASE_DIGEST" examples/store/spec.json > manifest.json <<'PY'
import datetime, json, sys
project, base_version, base_digest, path = sys.argv[1:]
expires = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)
with open(path, encoding="utf-8") as source:
    spec = json.load(source)
json.dump({"project": project, "environment": "production", "base_version": int(base_version),
           "base_digest": base_digest, "spec": spec, "expires_at": expires.isoformat(timespec="seconds")}, sys.stdout)
PY
"$signer_dir/nexus-sign" sign -private "$signer_dir/release.key" -manifest manifest.json -out release.json
```

Review all manifest fields before signing. The 4 MiB input limit applies to the whole manifest. Include secret references in definitions and supply actual secret values through the integration configuration. Transfer the signed JSON file to the deployment operator using an authenticated channel. A release envelope contains the complete schema in readable base64.

## Apply the signed file

Provision the server with the public key file and set `NEXUS_RELEASE_PUBLIC_KEY_FILE` to its path inside the process or container before starting NexusCore. The signing key stays with the release operator. Freeze the intended project with its editor credential. For later changes, send the signed file to the frozen project's release endpoint. The following commands use curl on the loopback deployment and read `EDITOR_KEY` and `DEPLOY_KEY` from the operator's environment.

```sh
origin=http://127.0.0.1:8080
printf 'Authorization: Bearer %s\n' "$EDITOR_KEY" | curl --fail-with-body -sS \
  --header @- --json '{}' "$origin/v1/projects/$PROJECT_ID/freeze"
printf 'Authorization: Bearer %s\n' "$DEPLOY_KEY" | curl --fail-with-body -sS \
  --header @- --json @release.json "$origin/v1/projects/$PROJECT_ID/releases"
```

Freeze once. For deployments across a network, use an HTTPS origin. Retain the signed file until its result is known.

### Check a deployment after a lost response

With the destination project's editor or deploy credential, read `GET /v1/projects/{id}/releases/{sha256}`. Take the 64-character lowercase hex digest directly from the signed envelope's `sha256` property. It identifies the exact manifest bytes obtained by base64-decoding `payload`. Hashing the whole envelope file or taking the definition digest from `/schema` identifies a different artifact.

```sh
digest=$(python3 -c 'import json; print(json.load(open("release.json", encoding="utf-8"))["sha256"])')
printf 'Authorization: Bearer %s\n' "$EDITOR_KEY" | curl --fail-with-body -sS \
  --header @- "$origin/v1/projects/$PROJECT_ID/releases/$digest"
```

| Result | Meaning |
| --- | --- |
| 200, `{"sha256":"…","version":N}` | The receipt records the original installed version for that envelope, even after later releases. Read `GET /v1/projects/{id}/schema` for the current version. |
| 404, `release_receipt_not_found` | This project's database had no committed receipt for the digest at the instant of the read. An outstanding deployment may still commit. Check again after it settles. |
| 400, `invalid_receipt_digest` | Copy the exact lowercase `sha256` field from the signed envelope. |

This read reports historical commit state, including after envelope expiry or signer revocation. Only `POST /v1/projects/{id}/releases` authenticates a submitted envelope and can apply it. A retry requires the proper project deployment credential, a still-trusted signer and an unexpired signed envelope. Replaying an already committed release returns HTTP 200 with `{"version":N,"replayed":true}`. Use `GET /v1/projects/{id}/versions` for the project's version history.

An accepted envelope whose target definition matches the current digest records a deployment receipt and a `release.applied` audit event. It preserves the current schema version. For two different changes signed against the same base, the core serializes application. The first successful change advances the version. The competing change receives `409 version_conflict`. Review the currently installed definition and plan against its version and digest before signing a revised update.

## Verify a release implementation

Run `go test -race ./internal/release ./cmd/nexus-sign` on a system with Go and a C compiler. Tests cover key generation, signing, offline verification, expiration, payload changes, signature changes, wrong trust keys, malformed manifests, duplicate properties, version-field aliases and output overwrite prevention.

The envelope has four required JSON string fields. `format` is `nexuscore.release.v1`. `payload` is standard padded base64 of the exact manifest bytes. `sha256` is their lowercase SHA-256 hex digest. `signature` is standard padded base64 of an Ed25519 signature over the ASCII format, a zero byte and the raw 32-byte SHA-256 digest. The verifier checks the exact bytes before interpreting the manifest, requires an unexpired timestamp, and rejects duplicate and unexpected properties. A deployment endpoint must authenticate its caller and check the signed target, expected version and base digest against current state before altering any project.

## Rotate production signers with an offline trust root

The default installation pins one release public key. For live rotation, generate a separate Ed25519 root key pair on a protected offline machine. Mount the root **public** key in every core replica and set `NEXUS_RELEASE_ROOT_KEY_FILE` to that mounted path. With Compose, add an override that mounts the public file read-only and sets this environment variable in the `core` service. Roll out the same version of the core to every replica before enabling managed trust. The operator's instance admin credential and the offline root signature are both required for policy changes. Project editors and deployers cannot install policies.

Generate the first signed policy on the offline machine. Use an explicit ascending generation number and pass a public-key file for each release signer you authorize. Use the offline root private key exclusively for signing these policies.

```sh
"$signer_dir/nexus-sign" keygen -private "$signer_dir/trust-root.key" -public "$signer_dir/trust-root.pub"
"$signer_dir/nexus-sign" trust -private "$signer_dir/trust-root.key" -generation 1 \
  -public "$signer_dir/release.pub" -out trust-1.json
```

Transfer the signed JSON to the instance administrator. Install it on the destination core. The first valid policy activates release signing for root-managed instances.

```sh
printf 'Authorization: Bearer %s\n' "$NEXUS_ADMIN_TOKEN" | curl --fail-with-body -sS \
  --header @- --json @trust-1.json "$origin/v1/release-trust"
```

To rotate without interrupting releases, generate another release key pair. Sign generation 2 with two `-public` flags authorizing the current and next public keys, then install the policy. Switch signing operators to the new key. Sign and install generation 3 containing only its public key. To revoke all release keys, sign a higher generation with `-revoke-all` and install it. Existing applications continue serving requests.

Each signed policy replaces the complete set and allows up to eight distinct release keys. A policy cannot authorize its own offline root as a release signer. The control database persists the root fingerprint, highest accepted generation and signed policy. The core checks the offline signature for every release, and updates coordinate with in-flight deployments. Reinstalling the exact current policy is idempotent. An older generation or a different policy at an occupied generation fails. Once a policy is installed, a replica missing the correct root refuses releases, including those from a previously configured static signer.

Back up the root private key separately and keep a protected off-instance record of the current generation and policy. A full database restore also rewinds its high-water mark. Keep restored services private, reinstall the latest externally recorded policy and verify it before allowing deployments. Replacing the offline root is a separate authority recovery operation and has no network endpoint.

### Keep a signed trust checkpoint outside PostgreSQL

A database backup from before a signer revocation still contains the earlier, validly signed policy. A deployment that enables `NEXUS_RELEASE_TRUST_CHECKPOINT_FILE` has an independent reference. Supply the **latest externally retained, root-signed trust policy** in the same JSON format accepted by `POST /v1/release-trust`. Supply the corresponding public root through `NEXUS_RELEASE_ROOT_KEY_FILE`. The core verifies the checkpoint at startup. A missing or invalid configured file prevents that process from starting.

With Compose, make the two public artifacts readable by UID 65532 and writable only by trusted operators. Persist the host paths in deployment configuration. The following example updates the core on an installation with its database already running.

```sh
export NEXUS_TRUST_ROOT_PUBLIC_PATH=/srv/nexus-trust/root.pub
export NEXUS_TRUST_CHECKPOINT_PATH=/srv/nexus-trust/current-signed-policy.json
docker compose -f compose.yaml -f compose.trust.yaml up -d --no-deps --no-build --force-recreate --wait core
```

Include the vault override and the deployment's other existing overrides in this command when those services are enabled. The root's private signing key stays offline. Install the authenticated policy via the admin endpoint as described above. On first setup, a protected replica can serve application traffic while it waits for that installation.

| Installed database policy | Protected replica behavior |
|---|---|
| Absent, below the checkpoint generation, or a different signed policy at that same generation | Freezing and signed deployment return HTTP 409 with `trust_reconciliation_required`. Ordinary project reads continue. |
| Same generation and policy digest as the checkpoint | The installed signing keys govern updates. A signed empty key set keeps deployments disabled. |
| Higher generation signed by the configured root | The newer installed policy governs updates. Retain it outside the cluster and advance the checkpoint on all replicas. |

After recovery, keep the instance private. An instance administrator can resubmit the retained policy. The configured checkpoint also rejects proposed installations below its minimum or with a different digest at its generation. If the recovered database **already contains** a different policy at that generation, the existing generation-conflict rule requires a higher root-signed generation to resolve it. Verify a scoped read, the active signer's release and the retired signer's refusal before admitting deployments.

The checkpoint is loaded once per core process. Advance the independently retained file whenever trust changes, and recreate every replica with it. An older retained file protects only the policy history through its own generation. A replica that starts without this option follows its existing trust configuration. [Backup procedure](backup.md)
