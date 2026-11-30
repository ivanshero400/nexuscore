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
