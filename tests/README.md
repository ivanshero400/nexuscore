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
