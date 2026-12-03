# NexusCore

<p dir="rtl"><strong><a href="README.ar.md">اقرأني بالعربية</a></strong> · <a href="docs/install-ar.md">دليل التشغيل بالعربية</a></p>

<p dir="rtl">NexusCore أداة مفتوحة المصدر لبناء الجزء الخلفي من تطبيقك. تكتب تعريفًا واحدًا يصف البيانات والصلاحيات والعمليات، فينشئ لك جداول PostgreSQL وواجهات API. ابدأ بمثال المتجر لتجربته على جهازك.</p>

**Define your backend once. Run it on your own PostgreSQL.**

NexusCore turns one versioned JSON definition into real PostgreSQL tables, scoped HTTP APIs, OpenAPI contracts and transactional workflows. Build a store, an administration console or an AI client against the same project. Each project has its own database and credentials.

[![Verify](https://github.com/ivanshero400/nexuscore/actions/workflows/verify.yml/badge.svg?branch=main)](https://github.com/ivanshero400/nexuscore/actions/workflows/verify.yml)
[![Release audit](https://github.com/ivanshero400/nexuscore/actions/workflows/audit.yml/badge.svg?branch=main)](https://github.com/ivanshero400/nexuscore/actions/workflows/audit.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-234638)](LICENSE)

[Quickstart](#quickstart) · [دليل التشغيل بالعربية](docs/install-ar.md) · [Model guide](docs/models.md) · [Audit a release](docs/release-audit.md) · [Contribute](CONTRIBUTING.md)

NexusCore is in public preview. See the [releases](https://github.com/ivanshero400/nexuscore/releases) for tagged builds and the [verification report](reports/verification.md) for measured behavior.

## Quickstart

Use Linux or WSL2 with Docker Engine, Compose v2, BuildKit, OpenSSL and Python 3.10 or later. Run the commands inside your Linux shell. On WSL2, check from the same distribution that `docker info` can reach the engine and `docker compose version` reports Compose v2.

```sh
git clone https://github.com/ivanshero400/nexuscore.git
cd nexuscore
./ops/init.sh
docker compose up -d --no-build --wait
curl --fail http://127.0.0.1:8080/healthz
curl --fail http://127.0.0.1:8080/v1/capabilities
curl --fail http://127.0.0.1:8080/v1/guides/index
python3 ops/demo.py store
```

Open the loopback URL printed by the console and use the one-time login code printed in that terminal. The store demo creates an actual PostgreSQL-backed project with products, orders and a stock-reservation workflow. In the console, open Records, choose `products` and create a row with a SKU, title, unit price and stock. Use a decimal string such as `"19.95"` for the price. The five choices are `store`, `social`, `booking`, `rides` and `knowledge`. Repeating the command reopens the saved project. Use `--prepare-only` to provision from a noninteractive shell. Project credentials are saved under `.nexus/` with private permissions. Keep that directory and `.env` out of client bundles and Git.

If port 8080 is already in use, set `NEXUS_PORT=8081` in the generated `.env` before starting Compose. Use `http://127.0.0.1:8081` for discovery and run `NEXUS_URL=http://127.0.0.1:8081 python3 ops/demo.py store`.

PostgreSQL has no host port. Compose publishes the kernel on loopback. `docker compose stop` stops it and keeps its data, and `docker compose up -d --wait` starts it again. To rebuild a changed checkout, run `./ops/build.sh` before `docker compose up -d --no-build --wait`. The optional build argument environment variable `NEXUS_BUILD_CA` points to a CA bundle for a private build network.

## How it fits together

```mermaid
flowchart LR
    Definition["Versioned JSON definition"] --> Review["Plan and review"]
    Review --> Kernel["NexusCore · Go"]
    Apps["Your app · SDK · MCP client"] -->|"Scoped HTTP requests"| Kernel
    Kernel --> Data["Project database · PostgreSQL"]
```

- **Build on a public contract.** Use the generated OpenAPI and scoped projections from your own app, the shipped console or a model client.
- **Guard business operations.** Declare workflows such as stock reservation across records in a database transaction. A stable idempotency key lets the supported operation return the original result after a lost response.
- **Review what changes.** Preview the full definition in development, then ship a signed update to the exact frozen production target.

![NexusCore project console showing the products schema](reports/console.png)

## Use NexusCore to generate a backend

Freeze the desired project revision. For a new Laravel service, run the project exporter’s preflight to check every declaration, then generate its tables, routes and role policies in a new release directory. The generated service can start on another server after the source core and PostgreSQL have shut down.

| Target | What the generated application runs |
|---|---|
| Laravel | A fresh, writable multi-resource backend with UUID foreign keys, paginated one-hop relationship reads, named service roles, field projections and fixed row predicates. Separate profiles support read-only catalogs and stock reservations with durable receipts. [Full-definition CRUD export](docs/standalone-project.md) · [Catalog](docs/standalone-catalog.md) · [Reservations and upgrades](docs/standalone-inventory.md) |
| Plain PHP | A read-only catalog containing the fields and records authorized at capture. [Catalog](docs/standalone-catalog.md) |
| Python / Flask | A read-only catalog, or a service running selected frozen integer expression functions such as a price calculation. [Catalog](docs/standalone-catalog.md) · [Functions](docs/standalone-flask.md) |

These profiles export backend APIs. A full marketplace export would also need account and payment lifecycles, every business operation and any requested administration screens. Each of those would need an implementation and equivalence tests on its target framework.

## Connect an independent application

1. A trusted operator uses `POST /v1/projects` with the instance's admin bearer and a JSON object such as `{"name":"Books"}`. Save the returned project ID, editor key and independent deployment key in server-side storage. For recoverable creation, send a unique `Idempotency-Key` and replay it with the original name after a lost response. The same active project and original credentials are returned. Changing the name gives HTTP 409. After archival, key revocation or root credential rotation, a replay returns the project ID and `credentials_available: false`.
2. An editor retrieves `GET /v1/projects/{id}/schema` and sends the desired complete definition with its base revision to `POST /v1/projects/{id}/schema/plan`. In development the database validates the migration under a savepoint. Review the returned changes, then send the same body to `POST /v1/projects/{id}/schema`.
3. Use `GET /v1/projects/{id}/schema?resource=products&fields=sku,title` to fetch only the selected field definitions. A record request such as `GET /v1/projects/{id}/data/products?fields=sku,title&limit=20` returns only selected values. Obtain the project's generated contract at `/openapi` under the same project prefix.
4. Assign a limited key to a backend integration, or use the project's auth flow and a user session in a browser. An owner-scoped resource uses `owner_field` on a required UUID field. Set `NEXUS_CORS_ORIGINS` on the server to the exact trusted web origins when using a separate frontend.
5. Use `GET /v1/integrations/paypal/instructions` for PayPal's operation schemas, configuration names, examples and security rules. Provider credentials belong to the project server. Identity guides are available at `GET /v1/projects/{id}/auth/instructions?method=passkeys`.

For a marketplace with buyer, seller or reviewer accounts, enable `session_access: "assigned_role"` in the project definition. Its editor assigns one declared policy to each verified account. Browser clients use their ordinary session token. Fetch `GET /v1/guides/account-roles` for the request shapes. [Account role guide](docs/account-roles.md)

A minimal first definition submitted to the plan and apply endpoints:

```json
{
  "base_version": 0,
  "spec": {
    "resources": [{
      "name": "products",
      "fields": [
        {"name": "sku", "type": "text", "required": true, "unique": true},
        {"name": "title", "type": "text", "required": true},
        {"name": "cost", "type": "decimal", "private": true}
      ]
    }]
  }
}
```

The response error object has a stable `code`, a safe `message` and, for validation errors, a `field` where available. Exact decimal values travel as strings. Use an `Idempotency-Key` for retried record writes and business operations.

## Call a server-side project function

Declare the function in the project's versioned definition, plan and apply it in development, and enable the isolated worker on the core host. An editor can issue a grant such as `function:quote` for a trusted application server. The application sends only the function's arguments.

```http
POST /v1/projects/{id}/functions/quote
Authorization: Bearer <function-scoped credential>
Content-Type: application/json

{"args":["3"]}
```

With the [example pricing definition](examples/price-function/spec.json), this request returns `{"result":"375"}`. Zero or negative quantities return HTTP 422 with `function_precondition`. The Python SDK call is `NexusClient.from_env().function("quote", ["3"])`. Fetch `GET /v1/guides/functions` for the runtime contract, or see the [setup and execution limits](docs/worker.md).

## Development, staging and production

Use the root-only `GET/POST /v1/projects/{id}/environments` endpoints for isolated deployment targets. POST accepts `{"environment":"staging"}` or `{"environment":"production"}`. A new environment starts empty with its own credentials. Apply the desired definition or import a portable project, then call `POST /freeze` with its editor. Freezing changes schema admission while application writes continue. Read the target's ID, `release_target`, version and digest before preparing a signed update. Approval state and deployment receipts are target-specific. Protect the signing private key on the operator machine.

The Go binary requires a dedicated PostgreSQL cluster. The bootstrap connection needs to create databases and roles. Each project has separate runtime and migration logins. Direct installation with a Go toolchain matching go.mod uses `go build -o bin/nexus ./cmd/nexus` and `go build -o bin/nexus-sign ./cmd/nexus-sign`. Supply `NEXUS_ADMIN_TOKEN` (32 or more random characters), `NEXUS_DATABASE_URL`, and `NEXUS_RELEASE_PUBLIC_KEY_FILE` (base64 Ed25519 public key). The default listen address is `127.0.0.1:8080`. The Compose defaults use a single trusted host. Remote deployments require TLS termination, secret storage, tested backups and appropriate network boundaries.

## Operator and client references

| Task | Guide |
|---|---|
| Validate and renew the HTTPS ingress certificate | [TLS operations](docs/tls.md) |
| Install from a clean host in Arabic | [Installation](docs/install-ar.md) |
| Design typed fields, keys and relations | [Schema](docs/schema.md) · [Scoped queries and cursor pages](docs/query.md) |
| Compile and apply a project definition from the command line | [nexusctl](docs/cli.md) |
| Connect a dashboard, agent or application | [Console](dashboard/README.md) · [MCP](mcp/README.md) · [SDKs](sdk/README.md) |
| Configure passwordless login and social providers | [Identity](docs/auth.md) |
| Deploy signed changes and rotate trusted signers | [Releases](docs/releases.md) |
| Use verification SMS across replicas and after recovery | [UTC allowance and upgrade](docs/auth.md#phone) · [Backup cutover](docs/backup.md#sms-send-budget-after-logical-restore) · Project guide `auth/instructions?method=phone` |
| Restore end-user email and password access | [Mailbox confirmation and passkey re-enrollment](docs/backup.md) · HTTP or MCP guide `restore-passwords` |
| Restore project service credentials | [Key recovery on the operator host](docs/backup.md) · HTTP or MCP guide `restore-keys` |
| Back up the dedicated cluster or move one project | [Backup and restoration](docs/backup.md) · [Transfer](docs/transfer.md) |
| Run application logic and side effects | [Workflows](docs/workflows.md) · [Triggers and schedules](docs/automation.md) · [Guarded formulas and WebAssembly](docs/worker.md) · [Jobs and webhooks](docs/jobs.md) |
| Store attachments, cache values and integration credentials | [Files](docs/files.md) · [Project cache](docs/cache.md) · [Vault](docs/vault.md) |
| Notify a signed-in user or send transactional email | [Notifications and SMTP](docs/notifications.md) |
| Verify payment status and refunds | [Payment integrations](docs/integrations.md) |
| Reproduce acceptance and performance checks | [Tests](tests/README.md) · [Measurements](reports/verification.md) · [Installation drill](reports/install.md) |

## License

NexusCore is published by [IvanShero](https://github.com/ivanshero400) under the [Apache License 2.0](LICENSE).
