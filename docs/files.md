# Project files

Each project stores private attachments in its own PostgreSQL database alongside its schema and records. A project database backup includes the files. PostgreSQL stores the file bytes in a `bytea` column. Operators can also enable the optional private S3 mirror described below.

| Method and project-relative path | Credential | Behavior |
|---|---|---|
| `POST /files?name=report.csv` | writer or editor | Send raw bytes. Returns metadata with immutable ID, name, size and creation time |
| `GET /files` | reader, writer or editor | List all file metadata, newest first |
| `GET /files/{object}` | reader, writer or editor | Download bytes with attachment disposition and content sniffing disabled |
| `DELETE /files/{object}` | writer or editor | Delete the attachment by ID |

Build the full path by prepending `/v1/projects/{id}`. Send the corresponding project credential as a Bearer token. Project readers can see every project attachment. For applications needing owner-only visibility, authorize the end user in the application backend and keep file-capable project credentials there.

Upload bodies contain 1 to 1,048,576 bytes. One project can keep 128 files and 16 MiB across all files. Concurrent uploads serialize the quota check and insert within a transaction. Repeating a valid upload with the same name and bytes returns the original object without increasing usage. A changed payload creates a separate ID; the original can be deleted explicitly. Unknown IDs return 404.

Names start with an ASCII letter or digit and may include letters, digits, single dots, underscores and hyphens. The maximum length is 96 characters. Files are opaque bytes, are never unpacked or executed, and are served as attachments. Applications distributing uploads to others should apply their own content and malware policy before distribution.

```sh
curl --fail --request POST \
  --header "Authorization: Bearer ${NEXUS_FILE_KEY}" \
  --header 'Content-Type: application/octet-stream' \
  --data-binary @./report.csv \
  "${NEXUS_URL}/v1/projects/${PROJECT_ID}/files?name=report.csv"
```

The `file.upload` and `file.delete` audit events commit atomically with their respective changes. The first file operation on a project created before the file module automatically installs the missing table. File storage does not require enabling custom application resources or altering the project's frozen application schema.

## Optional private S3 mirror

Editors can copy an existing attachment to an operator-configured S3-compatible bucket and later restore it into the same project. PostgreSQL remains the authoritative file store. Platform backups continue to include file bytes. Remote mirror objects have their own retention and billing under the bucket operator's control.

| Project route | Behavior |
|---|---|
| `POST /files/{object}/s3/mirror` | Sign a conditional PUT for the immutable attachment. A repeated request verifies existing remote bytes |
| `POST /files/{object}/s3/restore` | Fetch, verify and restore the bytes. Existing file quotas and retry deduplication also apply here |

Both routes require an editor credential and an empty body. The object ID comes from the upload response. Each key is fixed to `nexuscore/{immutable_project_id}/files/{object_id}` inside the configured bucket. The remote object's metadata contains its original safe filename. The digest includes the filename and the complete payload. Restore rejects altered content, missing metadata, invalid names and oversized objects. No remote delete or listing capability is exposed.

Set `NEXUS_S3_ENDPOINT` to a trusted HTTPS origin, `NEXUS_S3_REGION` to the bucket's signing region, and `NEXUS_S3_BUCKET` to an existing private bucket. Provide `NEXUS_S3_ACCESS_KEY_ID`, `NEXUS_S3_SECRET_ACCESS_KEY` and optional temporary `NEXUS_S3_SESSION_TOKEN` through the server deployment's secret manager. Give the credential only GetObject and PutObject under the intended bucket prefix. Enable the provider's public-access block and at-rest encryption. The adapter uses path-style GET and conditional PUT with the AWS SDK's SigV4 signer. The storage service must support signed custom metadata and `If-None-Match: *`.

During a local contract test only, set `NEXUS_S3_LOCAL_TEST=true` to permit a configured HTTP endpoint on a literal loopback address. Run `go test ./internal/files -run TestSignedMirrorAndIntegrity` for independent verification of the signature and body integrity against a local HTTP S3 fixture. Run `NEXUS_TEST_DATABASE_URL=... go test ./internal/server -run TestAttachmentMirrorRoutes` against a disposable PostgreSQL instance to exercise upload, mirror, local delete, restore, download and reader authorization. These tests use disposable credentials.

When the object store is offline, mirror and restore return HTTP 502 with `mirror_unavailable`. An existing local file remains available through the project's download endpoint. If restore returns HTTP 409 with `mirror_integrity`, recover the original bytes **and** the original `X-Amz-Meta-Nexus-Name` value using your bucket's recovery procedure before retrying. Sending another mirror request for that key preserves the existing conflicting object. [MinIO recovery results](../reports/release.md#s3-mirror-outage-and-attachment-integrity)
