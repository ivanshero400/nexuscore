# Contribute to NexusCore

## Start with a working example

Run the [quickstart](README.md#quickstart) on Linux or WSL2. `store` shows how a project definition, scoped records and a stock-reservation operation work together. See [the examples](examples/README.md) for booking, ride assignment, a social feed and a knowledge base.

| Area | Start here |
| --- | --- |
| HTTP routing and discovery | [internal/server](internal/server) |
| Project storage and migrations | [internal/store](internal/store) and [internal/engine](internal/engine) |
| Business operations | [internal/workflow](internal/workflow) |
| Applications and model clients | [sdk](sdk), [mcp](mcp) and [dashboard](dashboard) |
| Acceptance and recovery checks | [tests/README.md](tests/README.md) |

## Verify a change

1. Fork the project and create a branch. Keep the patch focused and update the applicable guide when the public contract changes.
2. Run `gofmt` on edited Go files, then `go test ./...` at the repository root.
3. For database-backed Go tests, set `NEXUS_TEST_DSN` and `NEXUS_TEST_DATABASE_URL` to an explicitly disposable PostgreSQL control database and run `go test -p 1 -count=1 ./...`. Packages that provision projects share a lock on that database.
4. Run the relevant [HTTP acceptance script](tests/README.md) on a fresh loopback instance. Start at `/v1/capabilities` and `/v1/guides/index`. Exercise the public API with project credentials scoped to the behavior under test.
5. In your pull request, describe the user-facing behavior and include the commands and results. Link to fixture data where it helps reviewers reproduce the result.

The [agent instructions](AGENTS.md) describe definition changes and credential boundaries. The [release audit guide](docs/release-audit.md) applies when reviewing a published tag or a model-assisted change.

Open an issue for a bug or feature. Send security reports through the [private reporting route](SECURITY.md).
