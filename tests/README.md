# Local acceptance and capacity checks

Use Python 3.10+ and a running, disposable NexusCore HTTP service backed by PostgreSQL. Both tools restrict the target to a loopback HTTP origin. Set `NEXUS_ADMIN_TOKEN` in the environment from your local secret store. Tests create fresh projects and rows and print their IDs. Each authenticated request uses the smallest test credential for that assertion. The root credential provisions projects.

~~~sh
python3 tests/examples.py --base http://127.0.0.1:8080
python3 tests/examples.py --base http://127.0.0.1:8080 --freeze
python3 tests/load.py --base http://127.0.0.1:8080 --rates 100 500 1000 2000 --seconds 10 --workers 32 > load-result.json
~~~

`examples.py` checks independent project keys, anonymous and read-only access, field projection, native foreign keys and uniqueness, write visibility, and racing reservations and assignments. With `--freeze`, it verifies that direct schema changes are rejected and exercises record and workflow operations after promotion. See the [example definitions](../examples/README.md).

`load.py` creates a dedicated project, provisions a schema, issues a writer credential and preloads a row. Each stage offers requests on a fixed schedule using persistent HTTP connections. The workload is 70% single-row reads, 20% lists of ten, and 10% inserts. Each stage uses the same project, so its row count grows. Pass `--server-pid 12345` on Linux to sample service RSS and CPU use in cores. The client shares the host with the service when run on loopback. A larger deployment with different data and indexes needs its own measurements.

The JSON output includes offered and completed rates, successful throughput, status counts, rate-limit responses, client-side admission drops, queue delay, successful P50/P95/P99, and service CPU/RSS when supplied. The successful latency includes the local generator queue. HTTP service latency starts when a worker dispatches its request. Generator queue delay measures scheduling and client congestion. It is separate from an application's background-job queue. HTTP status codes establish benchmark success. The example runner separately checks record contents and permissions. A high offered rate alone does not establish service capacity. Pass `--postgres-container NAME` when using a local PostgreSQL container that permits `psql -U postgres` to sample the project's database connection count once per second. The control database and any service background-job delays are outside that measurement. Capture the deployment configuration, DB version, and resource limits alongside your report.

### Signed production update

Start the local service with the public key for a disposable test key pair. Keep the private key on the client machine. This runner signs a package using the real CLI, exercises unsigned, altered, untrusted and misdirected bundles, validates authorized migration against stored data, and checks that replay cannot advance the version twice.

~~~sh
python3 tests/releases.py --signer ./nexus-sign --private-key /path/to/local-test-private.key
~~~

Run `python3 tests/access.py` to check role separation, cross-project access, secret-redacted key listing, scoped key revocation, archive/reactivation, concurrent idempotency, dry runs and refusal of data-losing migrations.

Run `python3 tests/files_batch.py` to verify transactional rollback and read-after-write inside a batch, binary attachment round trips, cross-project isolation, size limits, download headers and deduplication.

### Database grants and interrupted transactions

`NEXUS_TEST_DATABASE_URL` enables the local PostgreSQL integration test in Go. Use the control URL of your disposable test cluster. The test provisions two isolated databases and inspects project create/connect, runtime table read, schema mutation and privileged role flags using the actual migration and runtime logins.

~~~sh
NEXUS_TEST_DATABASE_URL="$NEXUS_DATABASE_URL" go test -v ./tests -run TestLocalProjectDatabaseGrants
python3 tests/restart.py --server ./nexus --postgres-container postgres-test
~~~

The restart test requires a local API binary, the matching loopback `NEXUS_DATABASE_URL`, the root credential and a Docker PostgreSQL container with local `psql -U postgres` access. It starts its own API process on a fresh loopback port. It waits for a real PostgreSQL row lock on a transaction's second change, kills that test process, restarts it, checks that both original values survived, and retries the transaction. It creates a disposable project. The main API stays running throughout.

`python3 tests/policies.py` verifies project-defined role rules on individual rows, lists, fields, sort, filter, create, update, method grants and changes to the effective policy. `python3 tests/events.py` opens a real SSE stream, compares committed, rolled-back, unrelated-resource and cross-project writes, then tests reconnect and revocation during an active subscription.


`tests/install.py seed --state PATH` writes a unique sample and freezes its project. After recreating the API and database containers against the same volume, run `tests/install.py verify --state PATH` using the original loopback origin. Set `--vault` on the seed phase when starting Compose with `compose.vault.yaml` to check persistence of a synthetic credential. The temporary state contains only credentials for the disposable project, including its deployment credential when testing the vault. Keep it private. See the [verified installation commands](../reports/install.md).

`tests/load.py --freeze --server-container NAME` measures the production data plane and records the Linux container's actual image ID, process metrics and the load host's CPU/cgroup memory limits. The PostgreSQL container option samples project DB connections separately.

Run `python3 tests/notifications.py --mailbox "$NEXUS_AUTH_DEV_MAILBOX"` on a disposable local instance with the private development mailbox configured on the server. Set `NEXUS_NOTIFY_BIN` to the built `cmd/nexus-notify` binary. The acceptance script creates real user sessions and a temporary certificate-verified loopback SMTP relay. It checks project authorization, recipient isolation, idempotent reads and sends, transactional email delivery and concurrent inbox quotas.


| Feature | Verification |
|---|---|
| [Project TTL cache](../docs/cache.md) | Set `NEXUS_TEST_DSN` to a disposable PostgreSQL control URL, then run `go test ./internal/server -run TestCacheLiveHTTP -count=1`. |
| [Project CLI](../docs/cli.md) | Run `go test ./cmd/nexusctl`. For live API acceptance, start the disposable local API and run `python3 cmd/nexusctl/test_live.py` with the local admin key, URL, `NEXUSCTL_BIN`, `NEXUS_SIGN_BIN` and `NEXUS_SIGNING_KEY_FILE` matching the instance’s disposable trust key. |
| [Scoped queries and cursor pages](../docs/query.md) | Run `python3 tests/query.py --base "$NEXUS_URL" --mailbox "$NEXUS_AUTH_DEV_MAILBOX"` using the same private mailbox as the disposable API. |
| [In-app notifications and email](../docs/notifications.md) | Run the TLS SMTP acceptance above to check independent real sessions and a local mail receiver. |

### Webhook worker recovery and dispatch delay

On Linux with Python 3.10+, Docker and the local `postgres:17-alpine` image, run the following from the repository root. Allow about 90 seconds for the real 60-second lease and fixture setup.

```sh
bin_dir=$(mktemp -d)
go build -o "$bin_dir/nexus" ./cmd/nexus
go build -o "$bin_dir/nexus-webhook" ./cmd/nexus-webhook
python3 tests/run_queue_recovery.py --core "$bin_dir/nexus" --worker "$bin_dir/nexus-webhook"
```

The runner starts its own PostgreSQL container and core on ephemeral loopback ports. The test receiver commits a delivery ID in SQLite, then withholds the HTTP acknowledgment while the test kills the worker. A replacement processes a backlog of 64 immediately eligible jobs and 32 delayed by two seconds. The test checks each signed payload and the final queue status through HTTP. It verifies that the interrupted job reaches the receiver twice and commits one effect. The JSON reports elapsed time between those two arrivals and nearest-rank dispatch percentiles for each cohort. Dispatch delay includes backlog, worker polling and local HTTP transit. Use `--output PATH` to save the JSON.

### PostgreSQL crash with the core still serving

On Linux with Docker and a locally cached `postgres:17-alpine` image, build the native core and run:

```sh
bin_dir=$(mktemp -d)
go build -o "$bin_dir/nexus" ./cmd/nexus
python3 tests/run_database_recovery.py --core "$bin_dir/nexus"
```

The runner owns a fresh database container and anonymous volume. It sends SIGKILL to that database after recording successful writes in two frozen projects, observes the HTTP readiness and write responses while the database is down, and starts the same container. It keeps the original API process running. The scenario verifies record IDs and payloads, schema digests, project isolation and idempotency receipts using the original credentials. Use `--output PATH` to save the result. Recovery timing begins just before the Docker start command and includes 50 ms polling intervals.

### Sustained load against a frozen project

With a local `postgres:17-alpine` image, Python 3.10+, Docker and Go on Linux, run:

```sh
bin_dir=$(mktemp -d)
go build -trimpath -o "$bin_dir/nexus" ./cmd/nexus
python3 tests/run_soak.py --core "$bin_dir/nexus" --output /tmp/nexus-soak.json
```

The runner starts a private core and database on loopback. It offers 800 requests/s in five successive 60-second windows against one frozen project. Each window uses 48 HTTP clients and a mix of 70% point reads, 20% ten-record lists and 10% inserts. The queue is bounded; the report records arrivals the generator dropped separately from dispatched requests. Latency percentiles are per window. The core, database and seed row persist when the clients reconnect between windows.

After the final window, a writer credential walks every cursor page to check the seed, unique labels, strictly ordered record IDs and the row count against successful inserts. The runner also measures core memory and project database connections following 40 seconds of idle time, verifies readiness and reads the seed again before removing the fixture. Allow about six minutes.

### API replica loss after a committed write

On Linux with Docker, Python 3.10+, Go and a local `postgres:17-alpine` image, run:

```sh
bin_dir=$(mktemp -d)
go build -trimpath -o "$bin_dir/nexus" ./cmd/nexus
python3 tests/run_replica_recovery.py --core "$bin_dir/nexus" --output /tmp/replica-recovery.json
```

The runner starts two separate API processes on loopback with one fresh PostgreSQL volume. Sixteen pairs of simultaneous requests submit the same logical write through both processes. A one-shot local relay then forwards another write, observes a successful upstream response and closes its downstream socket before the caller receives headers. The runner kills that API process and directs the original request to the surviving endpoint. It checks receipt identity, conflicting replay rejection, cursor continuity, the frozen definition and revocation on a replacement replica. The reported interval starts just before sending SIGKILL and ends when the surviving API acknowledges the replay on an existing client connection.

### Physical PostgreSQL standby promotion

On a Linux Docker host with a local `postgres:17-alpine` image, Python 3.10+ and Go, run:

```sh
bin_dir=$(mktemp -d)
go build -trimpath -o "$bin_dir/nexus" ./cmd/nexus
python3 tests/run_postgres_promotion.py --core "$bin_dir/nexus" --output /tmp/postgres-promotion.json
```

The drill creates its own primary and standby with separate data volumes. One frozen project is in the physical base backup. The test creates the second while streaming WAL and enables synchronous remote apply before its final writes. Immediately after the last HTTP acknowledgment it kills the primary, checks the original core's readiness response, promotes the standby and starts a fresh core pointed at its loopback port. The original project keys then verify the frozen schemas, record IDs and contents, idempotency receipts, attachment bytes and access decisions. The final write and replay exercise the promoted database as a primary. Timing starts at the kill command and includes the readiness check, promotion, core launch and first verified read. The harness selects the replacement database explicitly.

### Automatic failover behind a TLS listener

On Linux with Docker, a local `postgres:17-alpine` image, Python 3.10+, Go, OpenSSL and HAProxy 2.6 or later built with TLS support:

```sh
bin_dir=$(mktemp -d)
go build -trimpath -o "$bin_dir/nexus" ./cmd/nexus
python3 tests/run_ingress_recovery.py --core "$bin_dir/nexus" --haproxy "$(command -v haproxy)" --output /tmp/ingress-recovery.json
```

The test generates a private CA and a certificate for its one loopback HTTPS origin. HAProxy terminates TLS and forwards HTTP to two temporary local API processes that share a new PostgreSQL database. The client sends every measured probe to the same origin on a fresh, verified TLS connection. A response header added by the test proxy identifies the serving process. The script kills the primary API, observes the health-check state and verifies an idempotent write on the backup. It then stops the database while the backup API remains alive, waits for the proxy to withdraw the last backend, and restarts the database. The authenticated read and write must recover through the same listener. The report counts observed probe responses, and separates the observed backend state change from the first successful application read.

### S3 attachment recovery with MinIO

On Linux with Docker, a cached `postgres:17-alpine` image, Go, Python 3.10+, a MinIO server binary and rclone with S3 metadata support, run:

```sh
bin_dir=$(mktemp -d)
go build -trimpath -o "$bin_dir/nexus" ./cmd/nexus
python3 tests/run_s3_recovery.py --core "$bin_dir/nexus" --minio "$(command -v minio)" --output /tmp/s3-recovery.json
```

The test creates a private loopback MinIO instance, a temporary bucket, scoped core projects and a separate PostgreSQL volume. It uses the core's file API to mirror a 1 MiB attachment, then reads its bytes and filename metadata through an independent S3 client. It stops and restarts MinIO on the same data directory to exercise unavailable storage and recovery. The test also replaces the remote object inside the temporary bucket to check how mirror and restore handle changed content and a changed filename. The runner generates its own credentials, checks private access and removes the fixture on exit.

### Named PostgreSQL point-in-time recovery

On Linux with Docker, a cached `postgres:17-alpine` image, Go and Python 3.10+, run from the repository root:

```sh
bin_dir=$(mktemp -d)
go build -trimpath -o "$bin_dir/nexus" ./cmd/nexus
python3 tests/run_point_in_time_recovery.py --core "$bin_dir/nexus" --output /tmp/nexus-pitr.json
```

The runner creates a disposable PostgreSQL instance, verifies a physical base backup and marks a WAL position after committing data in two frozen projects. It commits a row deletion, an edit, another insert and a file deletion beyond the marker. It seals the WAL archive and stops the source database before either recovery attempt. One restore requests an absent marker. A second restores the named point, starts a fresh core and verifies the historical state using the original project credentials. The JSON includes the base-backup and WAL evidence, both target checks and the elapsed time to an authenticated read. [Operator procedure](../docs/backup.md#recover-to-a-named-point-before-a-change)


### Restore a pinned project vault

From the repository root on Linux, use Docker Compose, OpenSSL, a Go toolchain with cached dependencies, Python 3.10+ and cached `postgres:17-alpine` and `alpine:3.23` images.

```sh
python3 tests/recovery.py --go "$(command -v go)" --output /tmp/nexus-vault-recovery.json
```

The test runs the shipped logical backup and restore scripts on dedicated databases. Two project deployments store different synthetic Stripe webhook secrets, and one rotates its secret before backup. The fixture retires its source master-key volume and attempts two private starts against the restored cluster, one without a master key and one with a different valid key file. It then provisions a fresh key volume from its separate escrow copy. Local HTTP callbacks authenticate signed, unsubscribed Stripe events without a merchant account, external requests or payment transactions. The JSON records the recovered credential revisions, authorization checks and file and data checks. The test removes its temporary keys, databases and dump after the run.

### HTTPS certificate rotation

On Linux with Docker, a cached `postgres:17-alpine` image, Go, OpenSSL, HAProxy 2.6+ built with TLS, and Python 3.10+, run from the repository root.

```sh
python3 tests/tls_bundle_chain.py
bin_dir=$(mktemp -d)
go build -trimpath -o "$bin_dir/nexus" ./cmd/nexus
python3 tests/run_tls_rotation.py --core "$bin_dir/nexus" --haproxy "$(command -v haproxy)" --output /tmp/nexus-tls-rotation.json
```

The offline test uses a DNS certificate issued by an intermediate CA. It exercises the operator command with the complete chain, a missing intermediate, unrelated trust roots and a passphrase-protected private key. The live test generates a private CA and renews a loopback IP certificate on a temporary HAProxy in front of two disposable core processes. Its runtime administration socket is local to a private test directory. Fresh HTTPS connections observe the certificates served during renewal. The final restart checks that the persisted certificate and the authenticated project state are usable. [Operator procedure](../docs/tls.md)

### Recover release trust after a signer was retired

```sh
python3 tests/recovery.py --go "$(command -v go)" --output /tmp/nexus-signer-recovery.json
```

This exercises the same private logical restore and pinned vault documented above. The source uses generation 1 to sign a real production release. After the quiesced backup it switches to generation 2, which retires that signer. Recovery uses the older database and a separately mounted generation-2 checkpoint. The test checks tenant reads while releases are blocked, reconciliation using the instance admin credential, rejection of retired signatures, an additive release signed by the current key, idempotent replay and advancement to generation 3. Signing keys and the generated SQL dump stay in disposable storage. [Operator setup](../docs/releases.md#keep-a-signed-trust-checkpoint-outside-postgresql)

To test the shipped Compose override separately, first build the local core image and signer. The runner checks invalid startup configurations and the first authenticated policy installation on a fresh, loopback-only deployment.

```sh
./ops/build.sh
bin_dir=$(mktemp -d)
go build -trimpath -o "$bin_dir/nexus-sign" ./cmd/nexus-sign
python3 tests/compose_trust.py --signer "$bin_dir/nexus-sign"
```

### Concurrent project load and quota accounting

Run from the repository root on Linux with Go, Python 3.10+, Docker and a locally cached `postgres:17-alpine` image.

```sh
bin_dir=$(mktemp -d)
go build -trimpath -o "$bin_dir/nexus" ./cmd/nexus
python3 tests/run_tenant_load.py --core "$bin_dir/nexus" --output /tmp/nexus-tenant-load.json
```

The test creates a dedicated database cluster and two frozen projects. A steady tenant is offered 100 requests/s. The other is first idle, then offered 500 and 1,400 requests/s. The last phase repeats 1,400 requests/s after setting its project budget to 120 per minute and waiting 61 seconds for a clean window. Each phase offers traffic for 15 seconds by default, followed by a drain. Each active tenant has its own generator process and 32 HTTP workers. Requests are 70% single-record reads, 20% lists and 10% inserts.

The report separates offered requests, generator drops, HTTP outcomes and latency. Its successful-request latency includes client queueing. CPU and process memory for the core describe the shared server. The runner also tests a second credential against the exhausted project, restores the budget, compares the two projects' server-side rejection counters with client observations, and scans each project to verify acknowledged record IDs and values. These stages measure a small local dataset on one host.


With Chromium and Python Playwright installed, run `python3 tests/browser_quota.py --core "$bin_dir/nexus" --chromium "$(command -v chromium)"` for the browser check. An allowlisted browser origin reads the retry header on an actual quota rejection. A second origin is denied access, and the local operator console displays the matching rejection count.

### OIDC issuer rollover and outage

Build the core, then run the following with Python 3.10+, the Python `cryptography` package, local Docker and a locally available `postgres:17-alpine` image.

```sh
mkdir -p .nexus
go build -trimpath -o .nexus/oidc-core ./cmd/nexus
python3 tests/run_oidc_recovery.py --core .nexus/oidc-core --output .nexus/oidc-result.json
```

The runner creates two frozen projects in a disposable PostgreSQL container. A local HTTPS issuer uses separate client registrations and callbacks, PKCE, a temporary CA and two RS256 signing keys. The test follows the registered HTTPS redirects, rotates the signing key, interrupts token exchange, rejects an invalid grant and verifies account continuity and project isolation through the public API. The JSON records response codes, counts and public certificate and binary digests. All network listeners bind to loopback.

### Interrupted PayPal order creation and capture

Run the following from the repository with Go, Python 3 and local Docker. The fixture uses the locally cached `postgres:17-alpine` image, generates its own merchant credentials and serves the PayPal contract over loopback HTTPS.

```sh
mkdir -p .nexus
python3 tests/run_payment_recovery.py --output .nexus/paypal-recovery.json
```

Two frozen projects use the normal editor HTTP routes and share one test merchant. The merchant records an order before returning HTTP 408 and records a capture before truncating its response. The test checks stable provider keys on retry, independent tenant orders, the actual ledger after reconciliation and refusal of a mismatched amount. The JSON contains effect counts and public response codes. The runner removes its PostgreSQL container and volume on exit.

### SMTP acknowledgement and sender loss

Use Go, Python 3, OpenSSL and local Docker with a cached `postgres:17-alpine` image. The runner starts a private implicit-TLS SMTP relay, two frozen projects, and native API processes on loopback.

```sh
mkdir -p .nexus
go build -trimpath -o .nexus/smtp-core ./cmd/nexus
python3 tests/run_smtp_recovery.py --core .nexus/smtp-core --output .nexus/smtp-result.json
```

To exercise a rolling upgrade, append `--provision-core /absolute/path/to/previous/nexus`. The previous binary creates the projects, opens them again to install its migration checkpoint and delivers one confirmed link. The current binary verifies that link, then the previous verifier checks a pending link issued by a current replica. The runner interrupts only its own sender after the relay receives DATA. It checks session continuity, pending delivery, concurrent verification and recovery after an SMTP 451 response. Reported relay counters cover the common six-message scenario. The optional pre-upgrade delivery is measured separately.

### SMS provider outage and project budgets

With Go, Python 3, local Docker and a cached `postgres:17-alpine` image, run the following from the checkout.

```sh
mkdir -p .nexus
python3 tests/run_provider_recovery.py sms --output .nexus/sms-recovery.json
```

The runner creates a disposable PostgreSQL instance and exercises the core's phone sign-in routes against a loopback HTTPS verification service. Two frozen projects use the same synthetic number and independent services. The report records public error codes, provider call counts, isolation and recovery. The provider credentials, phone number and verification codes stay out of the report.

### Passkey enrollment and replica restart

With Go, Python Playwright, Chromium and local Docker available, run the following from the checkout. The runner uses the locally cached `postgres:17-alpine` image and an isolated development mailbox.

```sh
mkdir -p .nexus
go build -trimpath -o .nexus/passkey-core ./cmd/nexus
python3 tests/run_passkey_recovery.py --core .nexus/passkey-core --chromium "$(command -v chromium)" --output .nexus/passkey-result.json
```

The runner provisions two frozen projects. Chromium performs WebAuthn registration and authentication with virtual CTAP2 devices and the browser's JSON conversion APIs. A local browser route supplies the HTTPS document origin. The test driver sends the resulting credentials to the native core over loopback HTTP. This covers browser credential serialization, server-side enrollment limits, revocation and restart. Physical authenticators and the deployment's HTTPS ingress require separate validation.

### Stripe refund recovery and webhook redelivery

Run with Go, Python 3, local Docker and a cached `postgres:17-alpine` image.

```sh
mkdir -p .nexus
python3 tests/run_provider_recovery.py stripe --output .nexus/stripe-recovery.json
```

Two frozen projects share a synthetic Stripe merchant and have separate callback signing secrets. The loopback HTTPS provider can return a stale object or truncate the reply after committing a refund. The drill follows the refund through the project's integration API, signed webhook and payment-event queue. The report records public statuses and merchant effects. Each run removes its disposable database.

### Signed release recovery across replicas

From the repository root, build the server and offline signer. The drill needs Python 3, local Docker and the cached `postgres:17-alpine` image.

```sh
mkdir -p .nexus
go build -o .nexus/release-core ./cmd/nexus
go build -o .nexus/release-signer ./cmd/nexus-sign
python3 tests/run_release_recovery.py --core .nexus/release-core \
  --signer .nexus/release-signer --output .nexus/release-recovery.json
```

The runner generates a temporary signing key, starts private loopback replicas and provisions two frozen projects on a fresh PostgreSQL instance. It checks an unchanged definition, drops the response to a committed update, stops the serving process and replays the original envelope on another replica. It also races two different updates signed for the same base and reads back version history and existing records. The output contains recovery observations. The runner removes its disposable database and signing material on exit.

### Import recovery with pending sign-in and lost confirmation

Build a local core and run the drill from the repository root with Python 3, Docker and a cached `postgres:17-alpine` image.

```sh
mkdir -p .nexus
go build -o .nexus/import-core ./cmd/nexus
python3 tests/run_import_recovery.py --core .nexus/import-core --output .nexus/import-recovery.json
```

The runner exports a frozen source and uses two development destinations. It starts a passkey ceremony through HTTP and checks the destination's response to an import. A query in the disposable database verifies that the pending ceremony was preserved. Updating only its expiration timestamp lets the runner exercise the expired case without waiting five minutes. At the other destination, a loopback relay drops the response after the import commits. The runner stops that API process and verifies the records, attachment and import audit event through the surviving process.

### Function policies and pricing quotes

On Linux, build both executables and run the PostgreSQL-backed workloads with a local Docker daemon and a cached `postgres:17-alpine` image.

```sh
mkdir -p .nexus
go build -o .nexus/function-core ./cmd/nexus
go build -o .nexus/function-worker ./cmd/nexus-worker
python3 tests/run_function_policy.py --core .nexus/function-core --worker .nexus/function-worker --bursts 128 --output .nexus/function-policy.json
python3 tests/run_function_quote.py --core .nexus/function-core --worker .nexus/function-worker --output .nexus/function-quote.json
```

The first runner checks two frozen projects with different formulas under the same name. It compares every accepted result against the project's expected calculation and categorizes temporary worker admission refusals separately. The quote runner registers the example pricing function through the schema API and invokes it in development and after freezing. A quantity of three returns 375 minor currency units through both HTTP and the stdio MCP server. A zero quantity returns `422 function_precondition`. The runner also verifies that the scoped function credential cannot invoke another function or manage project keys.

### Function worker loss and recovery

On Linux with Python 3, procfs, pidfd signaling and a cached PostgreSQL 17 Docker image, run from the repository root.

```sh
mkdir -p .nexus
go build -o .nexus/recovery-core ./cmd/nexus
go build -o .nexus/recovery-worker ./cmd/nexus-worker
python3 tests/run_worker_recovery.py --core .nexus/recovery-core --worker .nexus/recovery-worker --output .nexus/worker-recovery.json
```

The fixture makes a private copy of the worker and starts two frozen projects on a fresh database. It temporarily removes that copy, restores it, and interrupts a running worker using a pidfd after checking its parent process and executable. A separate invocation runs until its ordinary deadline while the neighbouring project calculates a value. The runner records HTTP outcomes, worker exit and time to successful follow-up calls.

### Client disconnect during function execution

Use Linux with procfs, Python 3 with `os.pidfd_open`, a local Docker daemon and a cached `postgres:17-alpine` image. From the repository root run

```sh
mkdir -p .nexus
go build -o .nexus/function-core ./cmd/nexus
go build -o .nexus/function-worker ./cmd/nexus-worker
python3 tests/run_function_disconnect.py --core .nexus/function-core --worker .nexus/function-worker --output .nexus/function-disconnect.json
```

The runner starts a private database and two frozen projects. It sends a complete HTTP request, confirms that the worker is running, then closes the client's connection. It measures how long the worker takes to exit and how soon the same project can complete another call. A connected request to the same function tests the normal deadline. The report includes per-project cancellation counters, audit counts and checks on the stored rows and schemas.

Run the TypeScript transport tests with `node --test sdk/typescript/run-function.test.mjs` using Node 24. The tests exercise the SDK against a loopback HTTP listener and verify its transport deadline with a controlled timer.

### WebAssembly signature checks before publication

On Linux, use the same local PostgreSQL Docker image and Go toolchain as the worker recovery test. The following commands run the draft, portable import and signed update checks on a disposable instance.

```sh
mkdir -p .nexus
go build -o .nexus/function-core ./cmd/nexus
go build -o .nexus/function-worker ./cmd/nexus-worker
go build -o .nexus/function-signer ./cmd/nexus-sign
python3 tests/run_function_preflight.py --core .nexus/function-core --worker .nexus/function-worker --signer .nexus/function-signer --output .nexus/function-preflight.json
```

For the upgrade checks, build the previous core and worker from a Git checkout containing revision `04df206`. The runner uses the previous core to create a historical development definition. The current core then checks the existing declaration on first freeze and accepts its correction. A separate database checks the current API with the previous worker and records the HTTP responses for both WebAssembly and expression functions.

```sh
previous_source=$(mktemp -d)
previous_core="$PWD/.nexus/function-previous-core"
previous_worker="$PWD/.nexus/function-previous-worker"
git archive 04df206 | tar -x -C "$previous_source"
(cd "$previous_source" && go build -o "$previous_core" ./cmd/nexus)
(cd "$previous_source" && go build -o "$previous_worker" ./cmd/nexus-worker)
python3 tests/run_function_preflight.py --core .nexus/function-core --worker .nexus/function-worker --signer .nexus/function-signer --previous-core "$previous_core" --previous-worker "$previous_worker" --output .nexus/function-preflight-upgrade.json
```

### Function calls during a signed rollout

On Linux, use a local Docker daemon with a cached `postgres:17-alpine` image. From the repository root run

```sh
mkdir -p .nexus
go build -o .nexus/function-core ./cmd/nexus
go build -o .nexus/function-worker ./cmd/nexus-worker
go build -o .nexus/function-signer ./cmd/nexus-sign
python3 tests/run_function_rollout.py --core .nexus/function-core --worker .nexus/function-worker --signer .nexus/function-signer --output .nexus/function-rollout.json
```

The test starts two loopback API processes connected to one disposable PostgreSQL instance. Its temporary launcher holds one admitted call per process at worker startup. After the signed formula update is acknowledged, the test releases the workers and compares their results and `Nexus-Definition-Version` headers to fresh requests. It also checks a busy WebAssembly update, a replayed deployment receipt, the project's row and its version history.

A second project applies six signed changes under traffic with one client per replica. In each window, the runner measures invocation latency and records calls completed before release dispatch, calls overlapping the HTTP release request, and calls started after acknowledgement. All timings use the local client's monotonic clock. The workload measures revision consistency during publication.

### Worker lifetime after API process loss

Run this on Linux with procfs, Python support for pidfds and `waitid(P_PIDFD)`, and a local Docker daemon with the `postgres:17-alpine` image already present. From the repository root run

```sh
mkdir -p .nexus
go build -o .nexus/function-core ./cmd/nexus
go build -o .nexus/function-worker ./cmd/nexus-worker
python3 tests/run_function_parent_loss.py --core .nexus/function-core --worker .nexus/function-worker --output .nexus/function-parent-loss.json
```

The runner starts a private database, creates two frozen projects and invokes an isolated function with a one-second deadline. It confirms that the child is active, signals only its own issuing API process and records the outcome for that exact child using a pidfd. The elapsed time to observed worker exit is an upper bound. Requests to the surviving replica use its loopback address directly.

The graceful shutdown checks cover both a connected call reaching its normal deadline and a successful short calculation. For the latter the client waits for HTTP `100 Continue`, signals the API, and sends the body over the admitted connection after the listener has started refusing new connections. The fixture also compares the frozen schemas, seed rows and audit counts and verifies that the other project's key is denied.

### Signed module update interrupted before commit

Run on Linux with procfs, pidfds, Python 3.10 or later and a local Docker daemon containing `postgres:17-alpine`. Build the core, worker and signer from the same revision.

```sh
mkdir -p .nexus
go build -o .nexus/function-core ./cmd/nexus
go build -o .nexus/function-worker ./cmd/nexus-worker
go build -o .nexus/function-signer ./cmd/nexus-sign
python3 tests/run_signed_validation_recovery.py --core .nexus/function-core --worker .nexus/function-worker --signer .nexus/function-signer --output .nexus/signed-validation-recovery.json
```

The runner provisions two frozen projects on a fresh loopback PostgreSQL instance. The signed file replaces a formula with a WebAssembly module and adds a nullable field. At the first interruption, the identified validation worker has consumed its original request and is waiting for EOF before compilation.

At the second interruption, validation has finished. The fixture holds a table lock on the disposable receipt table and checks `pg_locks` and `pg_stat_activity` for the specific writer waiting on its receipt insert while holding an application table DDL lock. A surviving API reads the exact receipt while that writer is pending. After each interruption the runner checks the original function, row, revision, history and audit through HTTP.

For the successful retry, two replicas receive identical copies of the original signed file. The fixture reads the receipt once while a writer is pending, then releases the table lock. It checks both responses, subsequent replay, the new column, the function result and the neighbour project. The reported retry duration includes the lock and observation time.

### Session lookups and logout from a shared source

From the repository root on Linux, use Python 3.10+, a Go toolchain matching `go.mod`, a local Docker daemon and a cached `postgres:17-alpine` image. Build the core from local source, or pass an existing executable with `--core`.

```sh
mkdir -p .nexus
go build -o .nexus/session-core ./cmd/nexus
python3 tests/run_session_budget.py --core .nexus/session-core --output .nexus/session-budget.json
```

The runner creates two frozen projects and verifies both accounts through a private mailbox on a separate setup replica. All measurements use one API process and one loopback source IP. It sends 72 authenticated session reads to one project, checks sign-in, logout and revocation in its neighbour, then idles for 61 seconds to let the fixed-minute windows expire. A three-request project quota tests that session and row reads share the budget and logout remains available. Each run includes the idle period.

To record legacy behavior for comparison, point `--core` at an earlier local binary and choose a separate report file. `--baseline` records the observed outcomes without requiring the corrected budget checks to pass.

```sh
python3 tests/run_session_budget.py --core /absolute/path/to/previous/nexus --baseline --output .nexus/session-budget-baseline.json
```

### Logical restore of sessions and pending sign-ins

From the repository root, use a local Docker daemon with cached `postgres:17-alpine` and `alpine:3.23` images, Python 3.10+ and the Go toolchain specified in `go.mod`. Build the core or pass an existing Linux binary of the host's architecture. The test compiles a small HTTP client and runs it inside each private API container.

```sh
mkdir -p .nexus
go build -o .nexus/restore-session-core ./cmd/nexus
python3 tests/run_restored_sessions.py --core .nexus/restore-session-core --output .nexus/restore-sessions.json
python3 tests/run_restore_inventory.py --output .nexus/restore-inventory.json
```

The first drill freezes two projects, verifies a password account in each and takes an instance backup with the source API stopped. It performs logout and consumes a magic link on the original installation after that backup, then restores privately through the shipped `ops/restore.sh`. It checks both the profile and a private note, including after reactivating the archived project. After the host verifies the current mailbox, the user sets a new password and recovers the original account and note. To reproduce historical behavior, supply `--baseline` and `--ops-dir` pointing to a trusted previous checkout's `ops` directory, and select a separate result file.

The inventory drill uses the repository's real SQL schemas with synthetic authentication rows. It checks that each transient table was cleared, confirms the saved account and SMS accounting, checks the removal of registered passkeys, and verifies that an incomplete recovery stays stopped. Both runners allocate their own internal Docker networks and remove only their fixture resources.

### Named roles on verified account sessions

On Linux with a local Docker daemon, a cached `postgres:17-alpine` image, Python 3.10+, Node.js 24 and the Go version from `go.mod`, run the following from the repository root. The client drill also runs a native TypeScript client and the real stdio MCP server.

```sh
mkdir -p .nexus
go build -o .nexus/roles-core ./cmd/nexus
go build -o .nexus/roles-sign ./cmd/nexus-sign
python3 tests/run_session_roles.py --core .nexus/roles-core --output .nexus/session-roles.json
python3 tests/run_session_role_updates.py --core .nexus/roles-core --signer .nexus/roles-sign --output .nexus/role-updates.json
python3 tests/run_account_role_clients.py --core .nexus/roles-core --output .nexus/role-clients.json
python3 tests/run_session_role_traffic.py --core .nexus/roles-core --output .nexus/role-traffic.json
```

The first runner compares two marketplaces from verified account sessions, then changes and revokes assignments on frozen projects while the clients keep their tokens. To include the compatibility check on the same database, pass `--previous-core /absolute/path/to/previous/nexus` to that runner. To record the legacy baseline separately, use the previous executable as `--core` with `--baseline` and a separate output file. The signed-update runner checks policy narrowing, alias retirement, restart, mode changes and project transfer. Each runner allocates and removes its own private PostgreSQL fixture.

The traffic drill offers 250, 600 and 1,000 reads/s in three short stages while a project editor revokes and restores one assignment. Use `--peak-rate 2000` for a three-second final stage of 2,000 offered reads/s. Repeat with `--lanes 16`, `32` or `64` to measure client concurrency under the same role changes. Each run uses a fresh fixture. It compares both replicas using per-request dispatch timestamps and reports in-flight responses and skipped arrivals separately.

## Restore a named account role after revocation

On Linux with Go, Docker Compose and cached `postgres:17-alpine` and `alpine:3.23` images, run these from the repository root. Use a local Linux core executable for the Docker host's architecture.

```sh
mkdir -p .nexus
go build -o .nexus/recovery-core ./cmd/nexus
python3 tests/run_restored_roles.py --core .nexus/recovery-core --output .nexus/restored-roles.json
python3 tests/run_restore_inventory.py --output .nexus/restored-role-inventory.json
```

The HTTP drill creates two frozen projects and takes a private logical backup. The source editor then revokes a reviewer. A separate recovered cluster must hold all three historical grants until its editor compares individual accounts with the current source. The runner checks fresh and old sessions, restricted rows and fields, review pagination, audit entries and the independently reactivated neighboring project. Both clusters publish zero ports. The inventory drill also checks older schemas, pre-existing review entries and restore failures.

To verify an upgrade, pass `--source-core /path/to/older/nexus` to the HTTP drill. To reproduce the historical behavior, use `--baseline --core /path/to/a3fcc9c/nexus --ops-dir /path/to/a3fcc9c/ops` with its own output file. The baseline expects a fresh login to regain the historical role.

## Restore project service keys from a current inventory

These drills require Linux, a local Docker engine with Compose, Python 3, Go, and cached `alpine:3.23` and `postgres:17-alpine` images. The recovery source and target run on private networks with zero published ports.

```sh
mkdir -p .nexus
go build -o .nexus/recovery-core ./cmd/nexus
python3 tests/test_restore_key_inventory.py
python3 tests/test_recovery_editor_file.py
python3 tests/run_restored_keys.py --core .nexus/recovery-core --output .nexus/restore-no-keys.json
python3 tests/run_restored_keys.py --inventory --core .nexus/recovery-core --output .nexus/restore-approved-keys.json
python3 tests/run_restore_inventory.py --output .nexus/restore-key-inventory.json
```

The source has two frozen bookstores. After backup its editor revokes a reader and a second editor, and the instance operator rotates the deployment key. The default drill exercises a fresh recovery editor and reads using a newly issued catalog key. In the inventory drill, only five credentials selected from the source's current HTTP metadata should work on the recovered instance, including explicitly approved keys for a store archived at the time of backup. Both drills check the source again after recovery.

Use `--source-core /path/to/older/nexus` when testing an upgrade. To reproduce the earlier behavior separately, run `tests/run_restored_keys.py --baseline --core /path/to/15b6bff/nexus --ops-dir /path/to/15b6bff/ops`. The inventory drill also checks large key sets, repeated recovery, malformed approvals and inconsistent snapshots. Read the [operator procedure](../docs/backup.md) for a real restore.

## Restore a bookstore account after a password change

Each runner creates a private Docker source and a separate recovery cluster. It needs Linux, Docker Compose, a cached `postgres:17-alpine` image, Python and the Go version in `go.mod`. Run one rehearsal at a time. Build the current binary and keep an independently identified previous binary for the upgrade case.

```sh
mkdir -p .nexus
go build -o .nexus/recovery-core ./cmd/nexus
python3 tests/run_restored_passwords.py --core .nexus/recovery-core --output .nexus/restored-passwords.json
python3 tests/run_restored_passwords.py --source-core /path/to/7c431fd/nexus --core .nexus/recovery-core --output .nexus/restored-passwords-upgrade.json
python3 tests/run_restored_password_compat.py --core /path/to/7c431fd/nexus --output .nexus/restored-passwords-previous-api.json
python3 tests/run_email_upgrade.py --previous-core /path/to/7c431fd/nexus --core .nexus/recovery-core --output .nexus/email-upgrade.json
python3 tests/run_restore_inventory.py --output .nexus/restored-passwords-inventory.json
python3 -B tests/test_confirm_recovery_email.py
```

The main drill changes one buyer’s password after backup and verifies three buyers’ credentials, mail delivery and private receipts through HTTP. One store is archived in the backup. The operator obtains the current UUID and email binding from the source. Fresh password recovery must preserve the same account and order history, and must keep the neighboring project private.

The in-place upgrade runner uses the same disposable database and a local TLS SMTP relay across both binaries. It checks a valid pre-upgrade session, pending link and two tenant-local accounts sharing an address.

The compatibility runner uses the previous core with the current restore scripts. It checks delivery and redemption separately and counts accounts and sessions in the recovered database. To run the historical control, pass `--baseline --core /path/to/7c431fd/nexus --ops-dir /path/to/7c431fd/ops` to the main runner. Keep baseline and acceptance outputs separate.

A disposable PostgreSQL database also exercises the shared per-address quota and verification during an operator decision. Set `NEXUS_TEST_DSN` to that database and run `go test -count=1 ./internal/identity -run '^(TestHeldEmailAdmissions|TestVerifyWaitsForRestoredEmailDecision)$'`. The inventory runner checks both directions of an inconsistent UUID and email mapping, empty password verifiers and preservation of the exact reservation set through two successive restores. [Operator instructions](../docs/backup.md)

## Restore a bookstore after a passkey has been revoked

Use the recovery prerequisites above, a local Chromium with WebAuthn JSON support and Python Playwright. The browser fixture intercepts its HTTPS localhost page locally. The source and recovery HTTP clients run inside their isolated Docker networks.

```sh
python3 tests/run_restored_passkeys.py --source-core /path/to/ab12be4/nexus --core .nexus/recovery-core --chromium /usr/bin/chromium --output .nexus/restored-passkeys.json
python3 tests/run_restored_passkeys.py --baseline --core /path/to/ab12be4/nexus --ops-dir /path/to/ab12be4/ops --chromium /usr/bin/chromium --output .nexus/restored-passkeys-baseline.json
python3 tests/run_passkey_recovery.py --previous-core /path/to/ab12be4/nexus --core .nexus/recovery-core --chromium /usr/bin/chromium --output .nexus/passkeys-in-place-upgrade.json
python3 tests/run_restore_inventory.py --output .nexus/passkey-inventory.json
```

The restore runner signs fresh WebAuthn challenges with the original devices after a post-backup password reset and checks owner-scoped receipts. Its second account is passwordless at backup time in an archived project. It verifies fresh device enrollment, original account IDs and cross-project rejection. The upgrade runner keeps the existing database and credentials while replacing the core processes. The inventory runner also checks that a missing passkey table stops recovery.

For a separate mixed data workload, run `python3 tests/run_soak.py --ramp --core .nexus/recovery-core --output .nexus/mixed-ramp.json`. It offers 500, 1,500 and 3,000 requests/s in successive 20-second windows on one frozen project. It reads back every page and checks the unique row count against acknowledged inserts, then checks readiness after 40 seconds idle.

## Verification SMS budget after a logical restore

Use Linux, local Docker Compose, OpenSSL, Python 3.10+, the Go version specified in `go.mod`, and cached `alpine:3.23` and `postgres:17-alpine` images. These drills allocate their own disposable databases. The HTTP tests configure a synthetic project-specific Verify service on each internal network and validate its TLS certificate. No API or recorder port is published.

```sh
mkdir -p .nexus
go build -o .nexus/recovery-core ./cmd/nexus
python3 tests/run_restored_sms.py --core .nexus/recovery-core --output .nexus/restored-sms.json
python3 tests/run_restored_sms.py --baseline --core /path/to/33a363c/nexus --ops-dir /path/to/33a363c/ops --output .nexus/restored-sms-baseline.json
python3 tests/run_restored_sms.py --core /path/to/33a363c/nexus --output .nexus/restored-sms-previous-api.json
python3 tests/run_sms_quota_boundaries.py --output .nexus/sms-sql-boundaries.json
python3 tests/run_sms_quota_upgrade.py --previous-core /path/to/22db194/nexus --core .nexus/recovery-core --output .nexus/sms-live-upgrade.json
python3 tests/run_restored_sms_rollover.py --core .nexus/recovery-core --wait-seconds 3600 --output .nexus/sms-real-rollover.json
python3 tests/run_restore_inventory.py --output .nexus/sms-inventory.json
```

The main HTTP test spends a two-send allowance on the source, then uses both the recovered public sign-in route and the independent provider counters to check for further sends. The backup contains a partially spent account and an archived project with no usage row. The runner also races three requests for the same project's next budget and checks the winning phone session against a private receipt. Its accelerated next-window check changes only the disposable recovered fixture’s cutoff and hour rows. Use `--source-core` to make the backup with an earlier binary while testing a newer API after recovery.

The live-upgrade control spends two of three slots on the previous API before starting the updated peer. Both peers must hold further starts on that tenant and keep its private receipt accessible. Two additional tenants had no usage at migration. The two API versions compete for an available slot and redeem each other's challenges.

The real-rollover runner uses PostgreSQL's actual UTC hour and a tenant runtime configured for UTC+05:45. Allow at least 65 seconds before the UTC boundary for setup. The default 180-second wait returns exit 77 when the next boundary falls outside the 65–180 second window. Use a full-hour timeout to start earlier in the hour. Use `--legacy-hours` with a historical binary and matching scripts to reproduce the earlier session-local window. The SQL boundary runner applies the installed triggers through four session time zones and also exercises historical cutoff equality and New York’s autumn clock change. The inventory runner checks the common recovery cutoff, repeat restoration, retained counts and incomplete storage. [Operator procedure](../docs/backup.md)

## SMS quotas on replicas with different time zones

Use the same private Docker prerequisites as the SMS recovery drill. Extract the previous executable from its local release image or build the previous revision in a separate checkout. Each command provisions its own frozen projects, two HTTP processes, a PostgreSQL instance and a TLS verification gateway. The observer records the session time zone and login on an accepted challenge without storing the destination or code.

```sh
python3 tests/run_sms_peer_timezones.py --baseline --core /path/to/22db194/nexus --output .nexus/sms-peer-before.json
python3 tests/run_sms_peer_timezones.py --core .nexus/recovery-core --output .nexus/sms-peer-after.json
python3 tests/run_sms_peer_timezones.py --source-core /path/to/22db194/nexus --core .nexus/recovery-core --output .nexus/sms-peer-mixed.json
python3 tests/run_sms_peer_timezones.py --source-core .nexus/recovery-core --core /path/to/22db194/nexus --output .nexus/sms-older-peer-joins.json
python3 tests/run_sms_peer_timezones.py --legacy-ahead --source-core /path/to/22db194/nexus --core .nexus/recovery-core --output .nexus/sms-peer-legacy-cleanup.json
```

The first two stores send in opposite peer order. Each has one project slot. The fixed-version runs also race the first reservation of a third store and compare the HTTP results with pending challenges, the saved UTC row and the provider's independent count. The `--legacy-ahead` variant places the first peer’s local hour one minute after the UTC bucket to exercise a previous API cleaning up what it considers an old row.

### A legacy tenant restored across a UTC boundary

For a quick database-only comparison, use the previous operator directory from commit `cfc859a` and the current checkout. These runs give only the initial cutoff sample a controlled value one microsecond before the current UTC hour. They preserve the real clock for tenant installation. The test submits the old API's reservation and cleanup statements using the tenant runtime login.

```sh
python3 tests/run_restore_inventory.py --delayed-sms previous --ops-dir /path/to/cfc859a/ops --output .nexus/sms-late-before.json
python3 tests/run_restore_inventory.py --delayed-sms current --output .nexus/sms-late-after.json
```

For a full HTTP comparison on an actual UTC boundary, launch the following runners between HH:58:00 and HH:58:25 UTC on a warmed host. Use separate terminals to test the same boundary, or run each at a different hour. Each run allocates its own installation, uses the `22db194` executable on the source, and restores with the updated executable. A test-only database trigger holds the operator's first tenant transaction until 250 milliseconds after the hour. The script records the earlier shared cutoff and both sides of the wait. It counts the provider's actual calls and checks the original shopper’s private receipt on the corrected version. The source API is stopped before recovery. Exit 77 records an invocation outside the required window.

```sh
python3 tests/run_sms_delayed_rollover.py --source-core /path/to/22db194/nexus --core .nexus/recovery-core --ops-dir /path/to/cfc859a/ops --expect-install-hour-hold --output .nexus/sms-late-http-before.json
python3 tests/run_sms_delayed_rollover.py --source-core /path/to/22db194/nexus --core .nexus/recovery-core --output .nexus/sms-late-http-after.json
```

### A phone verification transaction already waiting at the UTC boundary

```sh
python3 tests/run_sms_crossing_transaction.py --previous-core /path/to/22db194/nexus --core .nexus/recovery-core --same-hour-control --output .nexus/sms-lock-control.json
python3 tests/run_sms_crossing_transaction.py --previous-core /path/to/22db194/nexus --core .nexus/recovery-core --output .nexus/sms-lock-rollover.json
```

The first command runs a short same-hour control with two slots. For the second command, launch near HH:58 UTC so peer setup finishes 15–180 seconds before the boundary. The migrated store has one slot per UTC hour. The fixture holds the second number’s ordinary PostgreSQL advisory lock. It observes the older API actually waiting in a transaction before the hour changes, then releases the lock just after the boundary. The same transaction must create a challenge in the new hour. A retry on the updated peer must return HTTP 429, and the first buyer must still see the original private receipt. The report includes database timestamps and counts from the isolated TLS verification gateway.

### Signed pricing updates and worker interruption

Use Linux with pidfd support, local Docker, a locally cached PostgreSQL image, and the core, worker and signer from the same build. Each command provisions and removes a private PostgreSQL fixture.

```sh
python3 tests/run_book_price_release.py --core .nexus/function-core --worker .nexus/function-worker --signer .nexus/function-signer --output .nexus/book-prices.json
python3 tests/run_function_arguments.py --core .nexus/function-core --worker .nexus/function-worker --output .nexus/function-args.json
```

The price drill creates two frozen bookstores, sends six baskets across two replicas, applies two signed revisions and interrupts one test-owned native worker. It verifies versioned quotes, limited key access, idempotent release replays and both catalogs. The argument drill checks scoped OpenAPI, HTTP responses, invocation audit counts, and the offline worker CLI. To measure previous argument handling, pass `--legacy` with binaries built from revision `52a5c1b`.

### Standalone Flask expression export

Use Linux, Go on PATH, local Docker with the PostgreSQL image, and a Python 3.11+ virtual environment with Flask 3.1.3. Pass the virtual environment's interpreter to the HTTP comparison.

```sh
.venv/bin/python -m unittest discover -s sdk/standalone/tests
python3 -B sdk/standalone/tests/compare_formula.py
python3 -B tests/run_standalone_flask.py --core .nexus/function-core --worker .nexus/function-worker --python "$PWD/.venv/bin/python" --output .nexus/standalone-flask.json
```

The deterministic expression comparison checks the current Go evaluator against the shipped Python interpreter. The HTTP comparison exports `quote` and `fee` from a frozen bookstore through both a saved schema and the editor API. It stops the source API, removes the fixture database and compares the generated service's responses with the earlier source responses, then repeats the comparison after restarting Flask. The test uses separate secrets in temp files and checks for omitted catalog data and source credentials.

### Standalone Flask catalog and scoped snapshots

Use Linux, a locally cached PostgreSQL image, the compiled core and a Python 3.11+ virtual environment with Flask 3.1.3. The wire comparison also uses Node with native TypeScript support. The optional load measurement adds Waitress 3.0.2 to the benchmark virtual environment. The fixture starts all HTTP services on loopback.

```sh
go build -o .nexus/catalog-core ./cmd/nexus
python3 -B tests/run_standalone_catalog.py --core .nexus/catalog-core --python "$PWD/.venv/bin/python" --example-out .nexus/catalog-example --output .nexus/catalog-http.json
python3 -B tests/run_catalog_admission.py --core .nexus/catalog-core --output .nexus/catalog-admission.json
python3 -B tests/run_catalog_wire.py --core .nexus/catalog-core --python "$PWD/.venv/bin/python" --output .nexus/catalog-wire.json
.venv/bin/python -m pip install 'waitress==3.0.2'
python3 -B tests/run_standalone_catalog_load.py --catalog .nexus/catalog-example --python "$PWD/.venv/bin/python" --output .nexus/catalog-load.json
```

Choose a new directory for `--example-out`. The first fixture uses a named catalog key and two assigned seller sessions. It closes both source API processes, removes PostgreSQL and repeats its reads before and after a standalone restart. The admission test checks complete-response boundaries at 2,000 rows and 8 MiB, simultaneous two-row updates, unsupported stored rules, and authorization failures. The wire test compares native bytes returned by the Python and TypeScript SDKs and checks numeric, Unicode, binary and null values against detached read responses.

The benchmark accepts the generated test bookstore and starts its own Waitress process. It checks every returned row for the selected scope. Four five-second stages offer 100, 500, 1,000 and 2,000 requests per second. Check arrivals dropped by the generator, achieved throughput, response counts and latency separately.

For the before/after comparison of repeated reads, use the same generated database, manifest and key mapping. Keep the uncached runner and template from Git revision `7d59ce6` in a separate checkout. Copy the generated example to a private test directory and replace only its `app.py` with the one from that checkout. Run that checkout's load script against this copy and the current checkout's load script against the current example. Run the stages in separate processes on an otherwise idle host. The release measurements used the order uncached, current, current, uncached. Each startup generated fresh keys and checked all three scopes.

For the one-minute sustained measurement, rerun the load command with `--sustain`. It offers 120,000 listing reads with the same Waitress process and clients.

### Standalone PHP and Laravel catalogs

Use the disposable PostgreSQL fixture, a compiled NexusCore executable, a Flask virtual environment, Node with TypeScript support, PHP with PDO SQLite (SQLite 3.38+), and Composer for the Laravel target. The tested Laravel 13 lock requires PHP 8.3+ and its declared extensions. The plain PHP target supports PHP 8.2+.

```sh
go build -o .nexus/catalog-core ./cmd/nexus
python3 -B tests/run_standalone_php_catalog.py --core .nexus/catalog-core --python "$PWD/.venv/bin/python" \
  --php "$(command -v php)" --composer "$(command -v composer)" --example-out .nexus/books-php \
  --laravel-example-out .nexus/books-laravel --output .nexus/php-catalog-parity.json
python3 -B tests/run_catalog_wire.py --core .nexus/catalog-core --python "$PWD/.venv/bin/python" \
  --php "$(command -v php)" --composer "$(command -v composer)" --output .nexus/php-catalog-wire.json
python3 -B tests/run_php_catalog_recovery.py --php "$(command -v php)" --composer "$(command -v composer)" \
  --catalog .nexus/books-php --laravel .nexus/books-laravel --output .nexus/php-catalog-recovery.json
```

Choose new directories for the examples. The parity test exports the same frozen resource and authorized scopes to each runtime, then checks ordinary reads after removing the source API and database. Laravel dependencies are installed from the lock into a disposable copy. To repeat the install offline, first fill a private `COMPOSER_CACHE_DIR` with a standard locked install and set `COMPOSER_DISABLE_NETWORK=1` for the test. Omit `--composer` and `--laravel-example-out` for the standalone PHP comparison. Run the wire test again with `--resource research_notes` to exercise a different native resource name through the three generators and their independent routes.

The recovery drill rotates a key on the same listener, restores an invalid grant file and replaces a test copy of SQLite with a different, valid database. The data route must refuse integrity mismatches and recover its original rows when the matching database is restored. The lightweight health endpoint checks availability of the files and schema. The data endpoint verifies the SQLite file digest on authorized reads.

On Linux, the following drill starts a private Nginx listener and a dedicated two-worker PHP-FPM pool for each export. Run it as an unprivileged account with Linux pidfd support. It targets a worker in its own temporary pool, checks the replacement, stops the master, and checks the same endpoint after a fresh master starts.

```sh
python3 -B tests/run_php_fpm_catalog.py --php "$(command -v php)" --composer "$(command -v composer)" \
  --nginx "$(command -v nginx)" --fpm "$(command -v php-fpm)" --catalog .nexus/books-php \
  --laravel .nexus/books-laravel --output .nexus/php-fpm-recovery.json
```

For the load comparison, provide two executable paths for the same PHP-FPM build. One must run with OPcache disabled, the other with OPcache enabled and JIT disabled. Each executable can be a wrapper that starts FPM with its own INI file and forwards all arguments. Supply the private Composer cache used for the locked install. The benchmark runs five-second stages at 100, 500, 1,000 and 2,000 offered requests per second, validating the fields and records for each of three scopes. It records both sent requests and arrivals dropped before transmission.

```sh
export COMPOSER_DISABLE_NETWORK=1
python3 -B tests/run_php_fpm_load.py --php "$(command -v php)" --composer "$(command -v composer)" \
  --nginx "$(command -v nginx)" --fpm "$FPM_WITHOUT_OPCACHE" --fpm-opcache "$FPM_WITH_OPCACHE" \
  --catalog .nexus/books-php --laravel .nexus/books-laravel --artisan-cache --output .nexus/php-fpm-load.json
```

### Writable Laravel inventory reservations

Use a local disposable PostgreSQL container and an unprivileged Linux account. Provide a NexusCore binary, PHP with PDO SQLite, Composer, Nginx and PHP-FPM. The shell array below is for Bash. A private populated Composer cache can serve the locked dependencies with the network disabled. The PHP-FPM binary used for the reported load included OPcache, with JIT disabled.

```bash
go build -o .nexus/inventory-core ./cmd/nexus
export COMPOSER_DISABLE_NETWORK=1
runtime=(--php "$(command -v php)" --composer "$(command -v composer)" --nginx "$(command -v nginx)" --fpm "$(command -v php-fpm)")
python3 -B tests/run_laravel_inventory.py --core .nexus/inventory-core "${runtime[@]}" \
  --example-out .nexus/inventory-example --output .nexus/inventory-http.json
python3 -B tests/run_event_inventory.py --core .nexus/inventory-core "${runtime[@]}" --output .nexus/event-inventory.json
python3 -B tests/run_inventory_init_recovery.py --example .nexus/inventory-example --php "$(command -v php)" \
  --output .nexus/inventory-initialization.json
python3 -B tests/run_inventory_grant_wait.py --example .nexus/inventory-example "${runtime[@]}" \
  --output .nexus/inventory-grants.json
python3 -B tests/run_inventory_recovery.py --example .nexus/inventory-example "${runtime[@]}" \
  --output .nexus/inventory-recovery.json
```

Choose a new example directory. The tests issue native editor and scope credentials and remove the source database before the independent HTTP checks. The bookstore runner tests the last item race, repeated calls, seller isolation and a lost reply across server restart. The event ticket runner changes all seven compiler bindings and compares a large purchase with the native transaction.

The initialization drill races twelve commands on one new destination and models a process interrupted after linking its fully verified seed. It also tests a populated database and unrelated hard links. The grant drill holds the database writer lock, waits for an FPM worker to open that database and changes the grant before unlocking it. The storage drill forces a receipt insert failure, verifies stock and reservation rollback, retries the same request concurrently, then restarts the gateway and submits 2,048 identical requests. It restores an online SQLite backup into a different private file and checks the acknowledged reservation by HTTP while the old database is offline.

For an open-loop campaign of new purchases, use the same runtime arguments with an OPcache-enabled FPM executable. Each invocation provisions and removes its own native source and initializes an independent two-seller ledger. Four five-second stages offer 100, 500, 1,000 and 2,000 new reservations per second. Every purchase uses a different key. The runner verifies each response, joins the reservations and receipts, and reconciles both sellers' closing stock to the units actually bought. Run the journal modes separately on an idle host.

```bash
python3 -B tests/run_inventory_write_load.py --core .nexus/inventory-core "${runtime[@]}" \
  --journal-mode delete --output .nexus/inventory-new-sales.json
python3 -B tests/run_inventory_write_load.py --core .nexus/inventory-core "${runtime[@]}" \
  --journal-mode wal --output .nexus/inventory-wal-sales.json
```

### Source inventory handoff and recovery

Use the Bash runtime arguments from the writable Laravel example. Build the current core and signer, and point `PREVIOUS_CORE` to the native binary from the previous release (`6148193` for the measured mixed-version drill). These tests start independent local PostgreSQL containers and use fresh credentials.

```bash
go build -o .nexus/inventory-core ./cmd/nexus
go build -o .nexus/inventory-signer ./cmd/nexus-sign
python3 -B tests/run_inventory_handoff.py --core .nexus/inventory-core "${runtime[@]}" \
  --example-out .nexus/guarded-example --output .nexus/handoff-http.json
python3 -B tests/run_write_fence_recovery.py --core .nexus/inventory-core --signer .nexus/inventory-signer \
  --previous-core "$PREVIOUS_CORE" --output .nexus/handoff-recovery.json
python3 -B tests/run_restored_handoffs.py --core .nexus/inventory-core --output .nexus/handoff-restore.json
python3 -B tests/run_write_fence_clients.py --core .nexus/inventory-core --output .nexus/handoff-clients.json
```

The first test compares confirmed source sales against the generated seed, interrupts a scoped export, restarts both native API replicas and submits a new sale to the independent Laravel service. The second interrupts a database trigger installation and checks an older API writer during an upgrade. The logical restore uses the shipped backup and restore scripts and a second backup of the restored installation. The client drill calls the actual Python and TypeScript SDKs and read-only MCP.

To reproduce the open-loop comparison, run `python3 -B tests/run_write_fence_load.py --core .nexus/inventory-core --output .nexus/handoff-read-load.json` on an otherwise idle host. The runner alternates the order of normal and held states on the same two-replica dataset and checks every transmitted response. It records generator drops, latency from scheduled arrival and dispatch, process resources, sampled database connections and post-restart stock.

### Upgrading a live Laravel ledger

Use the Bash `runtime` array and the offline Composer setup above. Set `PREVIOUS_SOURCE` to the verified `NexusCore-ce124b2-source.zip` or its unpacked source root. The HTTP drill checks the original exporter's file digests before executing it. Use fresh output paths and run these checks as an unprivileged Linux user. The first command produces the old example used for the capacity and interruption checks.

```bash
go build -o .nexus/inventory-core ./cmd/nexus
go build -o .nexus/inventory-signer ./cmd/nexus-sign
python3 -B tests/run_inventory_ledger_migration.py --core .nexus/inventory-core "${runtime[@]}" \
  --previous-source "$PREVIOUS_SOURCE" --previous-example-out .nexus/ledger-before \
  --example-out .nexus/ledger-after --output .nexus/ledger-http.json
python3 -B tests/run_inventory_ledger_recovery.py --example .nexus/ledger-before "${runtime[@]}" \
  --journal-mode both --output .nexus/ledger-recovery.json
python3 -B tests/run_inventory_ledger_capacity.py --example .nexus/ledger-before "${runtime[@]}" \
  --output .nexus/ledger-capacity.json
python3 -B tests/run_signed_ledger_upgrade.py --core .nexus/inventory-core \
  --signer .nexus/inventory-signer "${runtime[@]}" --output .nexus/ledger-signed.json
python3 -B tests/run_inventory_migration_scale.py --output .nexus/ledger-scale.json
for mode in delete wal; do
  python3 -B tests/run_inventory_ledger_load.py --core .nexus/inventory-core "${runtime[@]}" \
    --previous-source "$PREVIOUS_SOURCE" --journal-mode "$mode" --seconds 3 \
    --output ".nexus/ledger-load-$mode.json" || exit 1
done
```

The HTTP fixture starts a disposable native PostgreSQL instance, generates the releases and removes the source before testing the Laravel gateways. The signed-update test brings the native source up to install each revision. The recovery runner places reproducible barriers in a child migration process, checks live SQLite writer contention, and interrupts the process. The capacity runner limits only its child process's file growth. Both use a separate private database per scenario. The scale runner preloads 10,000 and 100,000 sales using SQL and times the offline operator command. The two final runs create new purchases over HTTP, record unsent requests and reconcile every acknowledged receipt to the backup or successor. See the [release measurements](../reports/release.md#upgrade-a-live-laravel-ledger).

### Guarded signed ledger upgrades

Use the PHP runtime arguments from the live-ledger drill above and the verified `85ed3e9` source ZIP or its unpacked tree as `PREVIOUS_SOURCE`. Build the current core and signer. The checkout drill provisions a disposable project, signs private field additions and checks purchase replay through the independently generated Laravel gateways. The recovery drill invokes the local backup and restore commands against isolated PostgreSQL clusters and compares restored state with the held source.

```bash
python3 -B tests/run_guarded_ledger_upgrade.py --core .nexus/inventory-core \
  --signer .nexus/inventory-signer "${runtime[@]}" --previous-source "$PREVIOUS_SOURCE" \
  --output .nexus/guarded-upgrade.json
python3 -B tests/run_restored_guarded_revisions.py --core .nexus/inventory-core \
  --signer .nexus/inventory-signer --output .nexus/restored-guarded-upgrade.json
```

### Full-definition Laravel CRUD export

Run these checks on Linux as an unprivileged user. Use Docker with the local PostgreSQL test image, Python 3.11+, 64-bit PHP 8.3+ with PDO SQLite linked to SQLite 3.37+, Composer and a populated Composer cache for the pinned dependencies. The load runner also needs Nginx and PHP-FPM with OPcache. Start in the source root using Bash. Choose an unused sample path for each run.

```bash
mkdir -p .nexus
go build -o .nexus/project-core ./cmd/nexus
export COMPOSER_CACHE_DIR="$(composer config --global --absolute cache-dir)"
export COMPOSER_DISABLE_NETWORK=1
php_args=(--php "$(command -v php)" --composer "$(command -v composer)")
python3 -B tests/run_laravel_project_preflight.py --core .nexus/project-core \
  --output .nexus/project-preflight.json
python3 -B tests/run_laravel_project_export.py --core .nexus/project-core "${php_args[@]}" \
  --example-out .nexus/publisher-service --output .nexus/project-http.json
python3 -B tests/run_laravel_project_isolation.py --core .nexus/project-core "${php_args[@]}" \
  --example .nexus/publisher-service --output .nexus/project-isolation.json
python3 -B tests/run_laravel_project_load.py "${php_args[@]}" \
  --fpm "$(command -v php-fpm)" --nginx "$(command -v nginx)" --example .nexus/publisher-service \
  --seconds 3 --output .nexus/project-load.json
```

The preflight test submits the seven-resource ebook marketplace definition through the normal API, checks the issue paths for its unsupported modules and verifies that no partial release appeared. It also races four publishers on one new directory. The HTTP test removes its native service and disposable PostgreSQL container before exercising two seller roles against the generated Laravel application. The isolation test checks queued writes across grant rotation and reassignment, project/database identity and persistence across restart. The load test runs two PHP-FPM workers against one disposable SQLite database with 100, 500 and 1,000 offered requests/s, measures latency and records generator drops. [Operator guide and supported subset](../docs/standalone-project.md)

### Cold-chain dispatch

Run the dedicated fixture to exercise a frozen dispatch workflow, compare persisted records with its receipts, and test contention, retries and recovery on disposable PostgreSQL. [Local commands and request contract](../examples/coldchain/README.md)

### Parent and child records in an exported Laravel project

Use the native binary, PHP CLI, Composer and populated offline cache described under **Full-definition Laravel CRUD export**. From the repository root, reuse its Bash array of PHP and Composer arguments. Each command provisions a disposable PostgreSQL source and private SQLite destinations.

```bash
python3 -B tests/run_laravel_project_relations.py --core .nexus/project-core "${php_args[@]}" \
  --example-out .nexus/related-publishers --output .nexus/relations-http.json
python3 -B tests/run_laravel_relation_cycles.py --core .nexus/project-core "${php_args[@]}" \
  --output .nexus/relations-cycles.json
python3 -B tests/run_laravel_relation_recovery.py --core .nexus/project-core "${php_args[@]}" \
  --rounds 24 --output .nexus/relations-recovery.json
```

Choose a fresh directory for the example. The first fixture compares native and detached record responses. The second tests deletion within cycles and independent parent permissions. The third races two real PHP HTTP processes, restores a SQLite backup to a new file, then verifies every record and the new credentials through the restored service. In the generated example, set `NEXUS_DEMO_RELATIONS=1` before following its README to run the publisher/book walkthrough.

### Scoped relationship reads in generated Laravel projects

Use the prerequisites and `php_args` array from the full-definition CRUD instructions above. Each command creates a private source database, exports a project and runs Laravel locally with fresh credentials. Choose a new path for the generated example.

```bash
python3 -B tests/run_laravel_joined_reads.py --core .nexus/project-core "${php_args[@]}" \
  --example-out .nexus/publisher-joins --output .nexus/joins-http.json
python3 -B tests/run_laravel_join_recovery.py --core .nexus/project-core "${php_args[@]}" \
  --output .nexus/joins-restore.json
python3 -B tests/run_laravel_join_size.py --core .nexus/project-core "${php_args[@]}" \
  --output .nexus/joins-size.json
```

The HTTP comparison checks the same queries against PostgreSQL and the independent SQLite application. The recovery test interrupts a Laravel process after the first page, restores a SQLite backup to a separate file, and checks credential and installation boundaries. The size test varies the limit and field projection over the same 71 books. On Linux it samples the server process's peak resident memory. [Request and limits](../docs/standalone-project.md) · [Recorded local results](../reports/laravel-joined-reads.json)

### Native multi-resource write retries

Use a local NexusCore binary, Python 3.11+ and a locally cached `postgres:17-alpine` Docker image. Each command below creates a private PostgreSQL container and temporary loopback service processes. The recovery test interrupts only those disposable processes.

```bash
mkdir -p .nexus
go build -o .nexus/batch-core ./cmd/nexus
python3 -B tests/run_batch_replay_recovery.py --core .nexus/batch-core --output .nexus/batch-recovery.json
python3 -B tests/run_batch_retry_load.py --core .nexus/batch-core --output .nexus/batch-load.json
python3 -B tests/run_batch_receipt_size.py --core .nexus/batch-core --output .nexus/batch-size.json
```

The load fixture submits each five-table purchase three times across two API replicas. It compares all returned record IDs with every stored row. Each stage uses a fresh project to keep counts independent. Throughput and HTTP latency describe a short closed-loop run, including local request connection setup. Pass `--purchases 512` to the load fixture to run the recorded 4,608-request campaign. The recovery fixture exercises six linked sale entries across response loss, an active write fence and process restarts. The size test checks rollback and retry at the receipt byte limit. [HTTP request and retry rules](../docs/workflows.md#atomic-batches-of-record-operations)
