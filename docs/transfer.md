# Move a project between NexusCore installations

A portable transfer carries the active project definition, every application row and its UUID, and attachments with their original content IDs. The definition includes declared relationships, workflow definitions and isolated function modules. Use the source project's editor credential for export. Create a fresh destination project and use its own editor credential for import. The destination receives version 1 in development mode and its own keys.

The source may be in development or production. Export takes a consistent read-only database snapshot. Import requires a development project at version zero with no attachments, registered end users or pending sign-in challenges. The occupancy check includes unexpired email reservations, OAuth states, phone challenges and passkey ceremonies. An expired challenge alone permits import. A registered user continues to block import after challenges expire. The destination keeps its own authentication state and SMS usage counters. Open the destination to sign-in traffic after verifying the imported data. If it has already received traffic, drain in-flight sign-in requests before importing. An OAuth callback can consume its stored state before it finishes exchanging credentials with the provider.

Project editing, record writes and competing imports remain isolated while the new schema, rows and files commit in one transaction.

```sh
umask 077
printf 'Authorization: Bearer %s\n' "$SOURCE_EDITOR_KEY" | curl --fail -sS \
  --header @- "$SOURCE_ORIGIN/v1/projects/$SOURCE_PROJECT/export" -o project.json

printf 'Authorization: Bearer %s\n' "$TARGET_EDITOR_KEY" | curl --fail-with-body -sS \
  --header @- --json @project.json "$TARGET_ORIGIN/v1/projects/$TARGET_PROJECT/import"
```

Confirm the response's schema digest, row count and attachment count. Query a representative record by its original UUID and download a referenced attachment. If the import response is lost, read the destination schema and compare its digest with the source. Export the destination and compare the resources, rows by UUID, and files by ID and content against the original archive. An exact resubmission to a populated destination returns `409 target_not_empty`. That response alone cannot establish which data was installed. Use HTTPS for network transfers and store the archive in protected storage. It includes private application fields and file contents. Use the deployment signing process to approve later production changes.

## Archive contract

`format` is `nexuscore.project.v1`. `spec` holds the complete definition. `records` maps every resource name to an array including each row's original UUID in `id`. Exact decimal and 64-bit integer columns use strings, native byte columns use PostgreSQL hexadecimal bytea notation, and JSON fields retain their stored JSON structure. `files` holds entries with `id`, `name`, and Base64 `content`. Transfer the archive byte-for-byte to preserve arbitrary numerical literals inside user-defined JSON fields. The importer derives tables from the validated definition, checks the declared record fields, validates each attachment digest and enforces native constraints including cyclic foreign keys.

Portable transfers accept up to 20,000 application rows and 32 MiB of JSON, with the normal project attachment limits. Two concurrent transfers may run per core process. The destination retains its own credentials. Built-in identity data, account role assignments, sessions, API keys, provider credentials, job execution state, activity history and release receipts are outside the archive. Application-defined owner UUID fields are preserved. A destination identity migration or explicit owner reassignment is required before corresponding end users can access owner-scoped rows. Use the whole-cluster backup procedure for disaster recovery.

Run `PYTHONDONTWRITEBYTECODE=1 python3 tests/transfer.py` against a disposable loopback instance with `NEXUS_URL` and `NEXUS_ADMIN_TOKEN` set, and a configured release verification key. The test verifies editor scope, cross-project rejection, the production freeze, occupied targets, original UUIDs, cyclic foreign keys, numeric precision, binary fields, attachment identity and rollback after a late file-integrity failure.
