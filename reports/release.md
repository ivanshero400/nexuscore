# NexusCore v0.1.0-rc.1 — local release gate

**Result on 2026-11-30:** the self-hosted release candidate passed its local acceptance gate. The reference Compose deployment returned a healthy API on loopback, with a separate PostgreSQL service and a real store project. No public service or paid provider account was used.

| Gate | Result |
|---|---|
| Existing Laravel purchase ledger | Two successive upgrades preserved balances, caller aliases and original receipts. A lost migration reply and a storage failure both recovered. [Measured cutover, load and compatibility](#upgrade-a-live-laravel-ledger) |
| Build and source checks | Six static Linux executables built for AMD64 and ARM64. The full Go suite ran with the race detector and disposable PostgreSQL DSNs. Go vet, module checksum verification and govulncheck passed. AMD64 was executed. ARM64 was cross-compiled. |
| External clients | A real Chromium browser tested the independent console at desktop and mobile sizes. Standard-input/output MCP and Python and TypeScript clients read the same live record. The generated client and read-contract test were exercised. A read-only MCP regression rejected a stored tool-shaped instruction as an executable action. |
| Verification SMS costs after restore | Both the shipped API and the older API returned 429 on the restored database before either private gateway could send. The previously archived neighbor had no snapshot usage row. [SMS recovery](recovery.md#sms-usage-after-a-logical-restore) |
| Restored bookstore passkeys | A browser signed fresh challenges with the pre-backup devices. The recovered projects refused both. Newly enrolled keys read their owners’ original receipts. [WebAuthn and restore data](recovery.md#restored-bookstore-passkeys) |
| Restored bookstore accounts | On a logical restore of two frozen bookstores, historical passwords and sessions returned 401. An approved buyer set a fresh password and recovered the original private receipt. Two old-API links issued against a held address produced zero sessions. [Recovery drill](recovery.md#bookstore-password-changed-after-backup) |
| First installation and persistence | Clean Compose installation, project creation, data writes, vault metadata and persistence after container recreation passed. [Install drill](install.md) |
| Development and release | JSON/YAML CLI validation, dry-run, native schema application, stable-ID renames, freeze, correct target signature, independent approval for removals, and replay without a second mutation passed. A signed staging release was accepted by its own target; a package signed for the production environment was refused there. |
| Five independent projects | Store concurrency, social post visibility and unique follows, booking conflicts, exclusive trip assignment and knowledge relationships passed over HTTP. Application data writes continued after freeze. |
| Data, integrations and operators | Database grants, owner-scoped sessions, private projections, filtered relationship queries, revision-bound cursors, cache, files, scoped vault, queue leases, notifications, SSE, signed outgoing callbacks, triggers, scheduled jobs and rollback of failed transactions were exercised. Payment, identity, SMTP and object-store adapters used local fixtures. |
| Restore and transfer | Full backup restored a frozen project, its original credential, rows, relationships and a 1 MiB attachment to a new isolated cluster. Portable transfer kept identifiers and validated relationships before commit. [Recovery drill](recovery.md) |
| Load | A frozen Compose candidate processed 1,813 successful requests/s at an offered 2,000/s for ten seconds. A separate final-binary run used 64 clients, 20-second stages, authentication, PostgreSQL reads/lists/inserts and a frozen project. See the measured figures below. |

## Final-binary load on the shared local host

| Offered requests/s | Successful requests/s | Offered requests | Dropped before dispatch | HTTP error count | P95 end-to-end |
|---:|---:|---:|---:|---:|---:|
| 1,000 | 999.72 | 20,000 | 0 | 0 | 7.214 ms |
| 2,000 | 1,990.59 | 40,000 | 170 | 0 | 78.741 ms |
| 3,000 | 2,186.54 | 60,000 | 16,106 | 0 | 139.781 ms |

The high water mark at 3,000 offered requests/s included substantial load-generator shedding. The stages lasted 20 seconds each and shared hardware with other processes. The raw reports contain latency distributions, process CPU, RSS, observed database connections, request mix and timings. The queue timing in these reports describes the load generator. Measure worker dispatch lag separately for a deployment's real background workload. [Final binary](load-final-binary.json) · [Compose candidate](load-release.json) · [Baseline and pool tuning](verification.md)

### Five-minute load on one frozen project

The core from `c621259` ran on Linux AMD64 with Go 1.26.11 and PostgreSQL 17.12. A loopback generator offered 800 requests/s across five consecutive one-minute windows with 48 clients. Each window reused the same database, frozen schema and seed. The workload comprised 70% point reads, 20% ten-row lists and 10% inserts.

Of 240,000 offered requests, 239,936 reached the API and returned HTTP 200. The generator dropped 64 before dispatch. The measured windows including drain totalled 300.040 seconds, or 799.68 successful requests/s. The table shows per-window end-to-end latency including the generator's queue. Memory and connection counts are sampled peaks.

| Minute | HTTP 200 | Dropped before dispatch | P95 | P99 | Peak core RSS | Peak project connections |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 47,995 | 5 | 9.916 ms | 77.284 ms | 26.14 MiB | 9 |
| 2 | 47,941 | 59 | 10.073 ms | 88.509 ms | 26.30 MiB | 9 |
| 3 | 48,000 | 0 | 8.471 ms | 44.639 ms | 26.12 MiB | 8 |
| 4 | 48,000 | 0 | 7.219 ms | 37.028 ms | 26.12 MiB | 8 |
| 5 | 48,000 | 0 | 6.941 ms | 27.437 ms | 26.20 MiB | 8 |

After writes stopped, the same project credential read 240 cursor pages. The 23,994 unique rows matched the seed and 23,993 acknowledged inserts. The scan also verified unique labels and strictly increasing record IDs. After 40 seconds of idle time, the project database had zero connections, core RSS measured 24.89 MiB and the next seed read succeeded.

An initial run completed all traffic windows, but the verifier reused its setup socket after the core's 45-second idle timeout. The test now opens a fresh connection for readback. All figures above come from a fresh fixture that completed the entire check. This shared-host measurement covers five minutes and one traffic mix. Multi-hour endurance and multi-node failover still require separate tests. [Raw metrics](load-sustained.json) · [Reproduce the workload](../tests/README.md#sustained-load-against-a-frozen-project)

### Concurrent load across two frozen projects

On the four-core cgroup quota of the shared host, two independent generator processes exercised two project databases through one core. Each used 70% reads by ID, 20% lists and 10% inserts. The steady project was offered 100 requests/s for four 15-second windows. Both projects dispatched traffic in every second of the three concurrent windows. The last window started after the pressure project's one-minute counter had expired.

| Neighbor workload | Steady HTTP 200 | Steady P95 / P99 (ms) | Neighbor HTTP 200 / 429 | Neighbor dropped before dispatch | Peak sampled DB connections (steady / neighbor) |
|---|---:|---:|---:|---:|---:|
| Idle | 1,500 | 6.591 / 16.618 | — | — | 6 / — |
| 500 offered/s | 1,500 | 7.738 / 28.081 | 7,500 / 0 | 0 | 8 / 9 |
| 1,400 offered/s | 1,500 | 13.319 / 30.334 | 20,907 / 0 | 93 | 7 / 8 |
| 1,400 offered/s with 120/min budget | 1,500 | 18.636 / 117.722 | 120 / 20,572 | 308 | 8 / 8 |

The steady tenant had no generator drops or quota denials. Its higher tail latency under simultaneous traffic matters when sizing a shared deployment. These are client timings including queueing on the same host. A rate limit bounds admissions and does not reserve CPU or guarantee latency. Both projects retained the exact IDs and labels from all 3,451 acknowledged inserts plus their two seeds. Cross-project credentials were refused before and after the workload.

The previous metrics endpoint omitted three confirmed project quota rejections in a baseline check. The new process-local `rate_limited_since_start` matched all 20,572 measured project rejections plus two follow-up probes using different project credentials. The steady project's counter stayed at zero. The full JSON contains per-stage latency distributions, generator queue times, sampled PostgreSQL connections, CPU and RSS. An earlier campaign without the connection samplers also passed the quota and readback checks. [Raw measurements](tenant-load.json) · [Reproduce the campaign](../tests/README.md#concurrent-project-load-and-quota-accounting)

A separate Chromium 156 test read HTTP 429, the error code and `Retry-After: 60` from an allowlisted dashboard origin. A page from an unlisted origin could not read the response, and the project's Performance page showed one quota rejection. The private preview served the updated metric and OpenAPI response, and read-only MCP retrieved its guide. The projected store schema and sample product matched their pre-update digest.

### Webhook delivery after worker loss

A follow-up on Linux AMD64 ran the release candidate core and webhook worker against a fresh PostgreSQL 17 container with a temporary in-memory filesystem. The local receiver committed each effect to a SQLite file. After it committed the first delivery, the test killed the worker before it received the HTTP acknowledgment. The replacement delivered all 96 other jobs before retrying the interrupted job. That retry arrived 61.083 seconds after the first delivery. The receiver verified 98 signatures and recorded 97 unique effects. Its primary key on the delivery ID prevented a second effect.

| Cohort | Jobs | P50 | P95 | P99 |
|---|---:|---:|---:|---:|
| Immediately eligible backlog | 64 | 353.086 ms | 490.814 ms | 498.585 ms |
| Scheduled two seconds ahead | 32 | 549.063 ms | 591.674 ms | 594.355 ms |

A second run on another fresh cluster repeated the 98 signed deliveries and 97 unique effects. Its interrupted delivery returned after 60.758 seconds. Its immediate and delayed cohorts had P95 dispatch times of 320.829 ms and 446.338 ms. A separate cancellation during an active run removed the owned worker processes, core and database container.

Times run from the database's recorded eligibility time to arrival at the HTTP handler. They include the worker's polling interval, queue backlog and loopback transport. This single-worker recovery measurement covers one burst on a shared host. [Measured JSON](queue-recovery.json) · [Reproduce the experiment](../tests/README.md#webhook-worker-recovery-and-dispatch-delay)

### Post-RC database recovery fix

During a PostgreSQL crash the tagged binary returned a generic 500 for project-key writes. The maintenance build returns `503 database_unavailable` on the tested outage path and reconnects to tenant databases after readiness returns. The drill replayed 24 committed writes and checked both project boundaries. [Measurements and reproduction](recovery.md#postgresql-crash-with-the-core-online)

### API replica loss after a committed write

Two independent API processes shared one disposable PostgreSQL 17.12 primary on Linux AMD64. For each of 16 logical inserts in a frozen project, the client submitted a request to each process concurrently. Both responses carried the same record ID and content. A loopback relay then observed a successful response for a seventeenth insert and closed the client connection before returning any response headers.

After SIGKILL stopped the first process, the client replayed the uncertain write against the surviving process using its existing connection, project key and idempotency key. The returned record matched the upstream response. Elapsed time from sending SIGKILL to receiving the replay response was 6.004 ms in the recorded run. Changing the body under that key returned 409. A cursor opened on the first process continued on the survivor and returned all 16 matching records in order across six pages.

The survivor accepted a new write. A replacement process joined the same database and read the identical frozen definition. Both live processes returned all 18 records and rejected the writer key with HTTP 403 after revocation on the survivor. The client selected the surviving endpoint explicitly. Production load-balancer detection, host loss and database failover require separate tests. [Raw result](replica-recovery.json) · [Reproduce the drill](../tests/README.md#api-replica-loss-after-a-committed-write)

### Physical PostgreSQL primary loss

A real streaming standby on a separate volume was promoted after the primary was killed immediately after an acknowledged write. Both frozen projects, all 15 original receipts and a 256 KiB attachment survived. The first verified read through a fresh core took 969.272 ms from the kill command. This same-host test used synchronous remote apply and explicit promotion and routing. [Recovery drill and measurements](recovery.md#physical-postgresql-standby-promotion)

### Automatic API failover through TLS ingress

HAProxy 3.0.11 from Debian (`3.0.11-1+deb13u4`) served one loopback HTTPS origin in front of two core processes and a separate PostgreSQL database. A private CA authenticated the test certificate and its IP address. The client negotiated TLS 1.3. A client with an empty trust store rejected the certificate before sending credentials. Backend traffic stayed on loopback HTTP.

HAProxy polled `GET /healthz` every 200 ms and required two consecutive failures or successes to change server availability. Each client probe opened a fresh TLS connection to the same port, with 20 ms between completed probes and no proxy retries. A response header populated by HAProxy identified which server answered.

| Event in the recorded run | Observation |
|---|---|
| Primary API killed | The proxy reported the primary down after 294.854 ms. The first authenticated read from the backup returned the original record after 307.715 ms. The client observed 13 HTTP 503 responses before the successful read. |
| Write replayed on backup | The original credential, body and idempotency key returned the identical record. |
| Database killed with backup API still running | The proxy reported the last backend down after 284.417 ms and returned its own HTTP 503. |
| Database restarted | The proxy reported the backup up after 810.668 ms from issuing the Docker start command. The first authenticated read succeeded at 828.810 ms. A fresh insert and final list returned the two expected records. |

A second run on a fresh cluster reached the first successful backup read at 263.073 ms after API loss and 833.821 ms after database restart. Timings include polling and local connection establishment. They cover same-host API and dependency failures. Cross-host routing, production certificate lifecycle, failure of the proxy itself and deployment-specific recovery objectives require separate validation. [Raw measurements](ingress-recovery.json) · [Reproduce the drill](../tests/README.md#automatic-failover-behind-a-tls-listener)

### S3 mirror outage and attachment integrity

A native NexusCore build used a private MinIO `RELEASE.2025-09-07T16-13-09Z` server and an isolated PostgreSQL 17 instance. Two frozen projects uploaded the same 1 MiB payload with the same filename, which produced the same immutable file ID. Only the source project mirrored it. Independent S3 requests with rclone verified the exact bytes and original filename metadata under its project prefix. An anonymous S3 GET returned 403. A reader credential received 403 for both mirror and restore. After deleting the second project's local copy, its editor received 404 when attempting to restore from its own prefix.

| Event | Observed result |
|---|---|
| MinIO stopped | The editor received `502 mirror_unavailable`. The reader still downloaded the complete authoritative PostgreSQL attachment. After deleting the local copy, restore returned 502 and the file stayed absent. |
| MinIO restarted on the same directory | Restore and replay returned identical file metadata. The download matched all 1,048,576 original bytes. Time from starting MinIO to this verified readback, including readiness and two restore calls, was 334.492 ms. |
| One remote byte replaced, size and filename preserved | Mirror returned `409 mirror_integrity` and left the conflicting remote object untouched. Restore returned the same error and inserted no local file. |
| Original bytes paired with a different filename | Restore returned `409 mirror_integrity`. Replacing the object with its original bytes and metadata allowed a successful restore, leaving one local file. |

A second run with fresh services repeated the checks and completed the restart-to-readback interval in 327.993 ms. The operator-side test client used a private regular file for replacement so rclone preserved the filename metadata. An earlier streaming fixture write omitted the metadata and was corrected before measuring. The test used generated local credentials and the explicit loopback HTTP test setting. Production bucket policies, HTTPS certificates and object-version retention remain specific to the deployed service. [Raw result](s3-recovery.json) · [Reproduce the drill](../tests/README.md#s3-attachment-recovery-with-minio)

### Named database recovery before an application change

A verified physical backup and three archived WAL segments restored two frozen projects to the recorded named point after the source stopped. Authenticated HTTP reads confirmed the earlier stock and file contents. PostgreSQL refused to promote a separate restore aimed at an unavailable name. The successful restore reached its first authenticated read in 5.317 seconds on this host. The local Compose preview was updated and served the recovery guide through HTTP and a read-only MCP stdio session. Its store schema projection and first product matched their pre-update digest. [Procedure, results and limits](recovery.md#named-postgresql-point-in-time-recovery)

### Recover project payment credentials from a vaulted backup

Two fresh logical restores tested the original master key, a different key and an absent key. Only the independently retained original opened the pinned vault. Both projects accepted a correctly signed local Stripe event using their restored secrets and rejected the other tenant's signature. The test also covered secret rotation, expired signatures and deployment-only metadata access. After the preview core update, HTTP and read-only MCP served the revised recovery guide and the existing store schema projection and sample product matched their original digest. The full Go suite passed against a separate disposable PostgreSQL instance. [Results and scope](recovery.md#recover-a-pinned-vault-and-use-its-project-credentials)

### Live HTTPS certificate rotation

A private CA issued two leaf certificates with different keys for the same loopback IP. Two frozen projects used HAProxy 3.0.11 and one disposable PostgreSQL instance. Before any update, the operator CLI verified both correct bundles and refused a mismatched key, a wrong hostname and a renewal that fell short of the requested 30-day minimum. A separate DNS test exercised an intermediate CA and rejected incomplete chains, unrelated roots and an encrypted key that would otherwise need a passphrase.

| Phase | Observed result |
|---|---|
| Rejected candidate | HAProxy refused the mismatched key. Following transaction abort, the served fingerprint, persisted PEM and proxy PID still matched the original. |
| Live renewal | The proxy PID stayed the same. Fresh connections switched to the expected renewed fingerprint under the original CA. An established authenticated HTTPS connection served the correct record before and after the update. |
| Continuity | One background reader alternated between the two tenants using fresh connections. All 21 reads succeeded, 13 observed the old leaf and 8 observed the new one. Two read intervals overlapped the 4.755 ms renewal action. |
| Persistence | A new HAProxy process on the same port loaded the mode-0600 renewed bundle. After the restart, both tenants' data, idempotency receipts and cross-project denials were verified in 188.582 ms from the restart command. An untrusted client failed its TLS handshake before sending HTTP credentials, both before the live changes and after restart. |

Two runs used independent CAs and databases. The continuous reader covered the live transactions and stopped before the separate restart measurement. Public CA issuance, revocation services, DNS routing and coordination across multiple ingress hosts remain deployment-specific. The updated private preview served the first-run guidance over HTTP and read-only MCP and returned the original store schema projection and sample row. [Recorded result](tls-rotation.json) · [Operator instructions](../docs/tls.md) · [Repeat the tests](../tests/README.md#https-certificate-rotation)

### Recover release trust after a signer revocation

The optional signed checkpoint keeps a replica from trusting a release signer reinstated by an older database backup. The protected core continued serving the original inventory records while refusing both old and new signatures pending reconciliation. The administrator reinstalled the external generation-2 policy, the current signer deployed an additive version and the retired signer stayed blocked. The Compose startup smoke test, the existing signer rotation test and the Go suite on a disposable PostgreSQL cluster passed. The private preview served the release guide through HTTP and read-only MCP, and its projected store schema and sample product matched the pre-update digest. [Evidence and operating limits](recovery.md#restore-a-cluster-predating-a-signer-revocation) · [Configure the checkpoint](../docs/releases.md#keep-a-signed-trust-checkpoint-outside-postgresql)

## Selective discovery

For the store fixture, fetching the complete schema took 1,303 response bytes. Selecting the product resource took 460 bytes, and selecting only its SKU and title definitions took 301 bytes. The measurement counted uncompressed HTTP response bodies. [Discovery measurements](discovery.json)

## Delivery and remaining validation

The distribution contains the source, embedded SQL migrations, Docker and Compose definitions, standalone console, MCP server, SDKs and generators, examples, automated tests, bilingual installation instructions and operator guides. The architecture-specific binary archives contain the core, compiler client, signer, WASM worker, SMTP worker and webhook worker. Configure production ingress and provider credentials on your own installation; then perform the provider smoke tests and capacity checks described in the status document. [Feature status](../STATUS.md) · [Security verification](security.md)

## OIDC signing-key rotation and token service recovery

The binary built from `160ec90` submitted one authorization code twice to a local issuer that advertised HTTP Basic client authentication. When its token endpoint returned HTTP 503, the application received `401 invalid_credentials`. The OAuth library had tried a second authentication method after the first error. The core now selects the method during discovery and classifies the exchange error before responding. An issuer that omits its methods uses the OpenID Connect default of Basic. A POST-only issuer must explicitly advertise `client_secret_post`.

The corrected core completed the following sequence twice, each time with a new database, private CA, two frozen projects and independent client registrations. Each run followed seven HTTPS authorizations and callbacks. Five exchanges created sessions. The simulated outage returned `503 identity_unavailable` after one token request. A separate invalid grant returned `401 invalid_credentials` after one request. Repeating either callback was rejected locally. The runner followed the public authorization and callback endpoints with a TLS-verifying HTTP client.

Both original sessions read their profiles and owner-scoped records during the outage with zero issuer calls. The same upstream subject had separate local accounts in the two projects. After signing-key rotation, the core fetched the new public key and issued a fresh session for the original account. Fresh sign-ins after recovery preserved both accounts. Revoking one session left four other sessions usable. The fixture exercised a local issuer. Account registration, consent screens and real callback domains still require deployment-specific validation. [Raw results](oidc-recovery.json) · [Reproduction](../tests/README.md#oidc-issuer-rollover-and-outage) · [Application callback behavior](../docs/auth.md#social-sign-in)

The database-backed Go suite recorded 108 passed tests and subtests. The identity package also passed with the race detector, and `go vet ./...` completed successfully. After rebuilding the private Compose core, the original PostgreSQL container was still serving the preview. Readback of the store's projected product schema and one product matched its pre-update digest. The read-only MCP tool `identity_instructions` and the HTTP OAuth instructions returned the same recovery guidance. The API remained bound to `127.0.0.1:8080`.

## PayPal recovery after a lost payment response

The local merchant recorded a PayPal order and then returned HTTP 408. With the payment code from `1d57d7d`, the caller received `502 provider_error`. With only timeout classification corrected, a separate check submitted USD 34.05 under the original key and received HTTP 200 for the merchant's original USD 24.05 order. The corrected core reports `502 outcome_unknown` for the timeout and `409 payment_mismatch` for the conflicting representation. It compares the amount in minor units and checks the currency before returning a PayPal order from `create_order`.

The drill ran twice through the core's HTTP routes. Each run used a new PostgreSQL container, two frozen projects and one private HTTPS merchant fixture. Four create requests produced two orders, one per project. The merchant committed one USD 24.05 capture and then truncated its HTTP response. Both a status lookup and a repeated capture returned the same completed capture after reading the provider order. The merchant observed one capture request in total. Attempting to capture the first project's order from the second returned HTTP 404.

The fixture models a merchant retaining its idempotency keys for the duration of the run. Real PayPal acceptance, buyer approval, merchant retention settings and settlement still require testing with the operator's merchant account. [Measured responses and effect counts](paypal-recovery.json) · [Reproduce the drill](../tests/README.md#interrupted-paypal-order-creation-and-capture) · [Application recovery procedure](../docs/integrations.md#recover-an-interrupted-request)

The PostgreSQL-backed Go suite passed 121 tests and subtests. The server and integration packages passed with the race detector, and `go vet ./...` passed. After rebuilding the private core, the Compose preview kept its existing database container. Its product projection and sample data matched the pre-update digest. HTTP and read-only MCP returned the same PayPal recovery instructions.

## SMTP acknowledgement and sender loss

On `b474264`, the sign-in API stored an active challenge before calling SMTP. The local relay received a message and held its final reply while the test stopped the sending API process. A surviving replica exchanged the unconfirmed link for a session (HTTP 200). The corrected core reserves a quota slot under a separate digest, sends the message outside the database transaction, and changes that digest to its active form after confirmation. The original expiry is preserved. A crash before activation leaves an unusable reservation.

In both the clean-install and upgrade scenarios, the common drill issued six messages across two frozen projects. An unacknowledged link returned HTTP 401 after the sender exited. For an acknowledged link, two simultaneous exchanges returned one HTTP 200 and one HTTP 401. A temporary relay refusal (SMTP 451) returned HTTP 503 `mail_unavailable`. A fresh request succeeded and both original sessions continued to work. In the upgrade run, a separately issued link from the previous release still worked, while the older verifier refused a new pending link.

The PostgreSQL-backed Go suite passed 123 tests and subtests. The identity package passed with the race detector, and `go vet ./...` passed. The tests also verified that repeated temporary failures after client cancellation release the per-address quota, and that resetting a password during mail delivery prevents subsequent activation of that pending link.

The drill covers a local, authenticated TLS relay. Relay acceptance and delivery into a recipient's actual inbox are distinct events. The operator's mail domain and its delivery quality still require deployment-specific validation. [Raw measurements](smtp-recovery.json) · [Reproduction](../tests/README.md#smtp-acknowledgement-and-sender-loss) · [Application behavior](../docs/auth.md#delivery-failures-and-interrupted-requests)

The rebuilt private core was healthy on loopback with the original PostgreSQL container. The projected store schema and sample product matched their pre-update digest, and read-only MCP returned the same email recovery instructions as HTTP.

## SMS provider recovery and send limits

With the phone adapter from `1f0e982`, three consecutive upstream HTTP 503 responses filled a number’s three pending challenge slots. After the provider recovered, the next start returned HTTP 429 before a request reached the provider. Fixing only the stale slots revealed another issue. When the provider rejected the server’s service credentials during verification, the core reported `401 invalid_credentials` to the end user.

A failed start now clears the individual challenge which the client never received. The hourly counter keeps the dispatch attempt because the provider may have sent an SMS. An upstream authentication failure returns `503 identity_unavailable`. The adapter also treats an interrupted or unreadable provider response as service unavailability. Existing successful challenges retain their original expiry and attempt limits.

Two runs used separate disposable PostgreSQL instances and an authenticated HTTPS Twilio Verify fixture on loopback. Each had two frozen projects and the same synthetic number in separate provider services. After three failed sends, the first project started a fresh challenge, verified the code and recovered the original account. Reuse of the successful challenge returned 401. Seven outbound starts, including failed ones, exhausted its configured hourly cap. The next start returned 429 with zero additional calls to the provider. Both existing sessions remained usable and the second project completed two further sign-ins. Both runs produced identical counters.

The fixture verifies the local API and provider protocol. Carrier delivery, sender registration and billing require deployment-specific validation. [Measured responses and provider counters](sms-recovery.json) · [Reproduction](../tests/README.md#sms-provider-outage-and-project-budgets) · [Client and operator instructions](../docs/auth.md#phone)

The database-backed Go suite passed 126 tests and subtests. The identity and HTTP server packages also passed with the race detector, and `go vet ./...` passed. A canceled start preserved a separate valid challenge for the same number. The existing PayPal drill also passed through its original command after sharing the disposable-database runner. The rebuilt preview retained its original PostgreSQL container. Its product schema and sample data matched their pre-update digest, and read-only MCP and HTTP returned the same phone recovery instructions.

## Browser passkeys across a core restart

The drill used Chromium 156.0.8078.79, two frozen projects on a disposable PostgreSQL cluster and the public HTTP authentication routes. Chromium's native WebAuthn JSON APIs registered credentials and signed discoverable assertions using 19 independent virtual CTAP2 devices. Playwright supplied the local HTTPS document origin. A loopback HTTP driver forwarded the browser's actual credential objects to the API. The drill exercises the browser and server protocol. Physical devices, biometric prompts and the operator's real origin remain deployment checks.

With 15 registered credentials, two devices began valid enrollments and finished on separate core processes. Revision `97482b7` retained exactly 16 credentials, but returned `401 invalid_credentials` for the device that reached the limit at finish. The corrected result was one HTTP 200 and one `409 passkey_limit`. A new start at capacity also returned 409. The refused finish consumed its challenge, so freeing a slot required starting a new ceremony.

A device signed a login challenge, the process that started it stopped, and a replacement core completed the login against the same database. A second use of the assertion was rejected. After removing a credential, that device could no longer sign into the account, and a newly registered replacement succeeded. A separate project on the same browser origin retained its own credential. Two runs of the final binary produced identical counts and statuses, including five browser assertions per run. [Measured results](passkey-recovery.json) · [Reproduction](../tests/README.md#passkey-enrollment-and-replica-restart) · [Application guide](../docs/auth.md#passkeys)

### Project credential format compatibility

An initial full-suite run also saw an HTTP 403 while the SMS fixture froze a new project. Its diagnostic had omitted the specific error code, so the cause of that individual response is unconfirmed. The fixture now retains the relevant safe error codes. An independent database-backed regression confirmed that the HTTP router treated a valid 43-character project key starting with `nu_` as an end-user session. The original router returned 403 for the editor's project key listing and 401 for the reader's own schema. The corrected router checks the full session token format before dispatch. The same issued-format credentials then succeeded on their authorized routes, with role and project isolation preserved. [Reproducible regression](../internal/server/project_key_format_test.go)

The final PostgreSQL-backed Go suite passed 127 tests and subtests. The identity and server packages passed with the race detector, and `go vet ./...` passed. The rebuilt private preview retained the original database container. Its store schema projection and sample product matched the pre-update digest, and the HTTP and read-only MCP passkey guides agreed.

## Stripe refund recovery and webhook redelivery

Two frozen projects shared a simulated Stripe merchant over local HTTPS. Each project had its own webhook signing secret. The drill used the normal core HTTP routes, a disposable PostgreSQL 17 instance and the public job claim and acknowledgement routes. Two runs against fresh databases produced identical counts.

| Scenario | Observed result |
| --- | --- |
| A checkout lookup returned a different checkout belonging to the same project | The previous adapter sent a refund POST and the fixture recorded an effect against the other checkout. The corrected adapter returned HTTP 502 with `outcome_unknown` before any refund POST. |
| The merchant applied a USD 24.05 refund and the response was lost | The core returned HTTP 502. Retrying the original key with a receipt tagged to another checkout also returned 502. The next exact replay returned HTTP 200. Across three POST attempts the merchant recorded one refund. |
| A signed event named one refund, but the merchant lookup returned another | The core returned HTTP 502 with `provider_unavailable` and stored no receipt or job. Redelivery with the correct lookup stored one receipt. Repeating the event returned `duplicate` with no additional provider read. A queue consumer claimed and acknowledged exactly one job. |
| The other project attempted to read the checkout and refund | Both requests returned HTTP 404. The mismatched webhook signature returned HTTP 400. The other project had zero receipts after recovery. |

Five PayPal adapter cases also check exact order or refund identity during lookup, capture and refund preparation. The recovery logic can query a provider and retry an existing idempotency key. An already executed provider refund cannot be undone by reverting the core. Merchant sandbox validation with the deployment's registered callback remains open.

All 134 Go tests and subtests passed with a disposable PostgreSQL instance. The server and integration packages also passed the Go race detector, and `go vet ./...` passed. The PayPal HTTP recovery drill still recorded one capture after a lost reply. The rebuilt loopback preview returned identical Stripe instructions over HTTP and MCP. Its database container and the digest of the existing product schema and sample response matched their pre-update values.

[Raw results](stripe-recovery.json) · [Reproduce](../tests/README.md#stripe-refund-recovery-and-webhook-redelivery) · [Refund instructions](../docs/integrations.md#full-refunds)

## Signed release recovery across replicas

Revision `ebb2118` planned zero changes for a frozen project's installed definition, then advanced the schema from version 1 to 2 when the same definition arrived in a new signed envelope. That advance invalidated the base version of other packages signed for version 1. The corrected apply path compares canonical digests after validating the target and base. A valid unchanged release keeps the schema version and writes its own deployment receipt and audit event in the same transaction.

Two independent runs used fresh PostgreSQL 17 databases, temporary offline signing keys, local core processes and two frozen projects with identical starting definitions. Both runs observed the following results through public HTTP routes.

| Operation | Result |
| --- | --- |
| Submit a signed unchanged definition against version 1, then submit the same envelope again | Version 1 and its digest were preserved. The core added one release audit event and zero schema history entries. |
| Apply an effective update already signed for version 1, lose the response, and kill the serving process | The surviving core read the migrated schema and original record. Resubmitting the envelope returned HTTP 200 with the original version 2 receipt. In the archived run, 11.029 ms elapsed from requesting process termination through verification of the schema, row and receipt. |
| Submit two distinct signed changes based on version 2 through separate replicas | One became version 3. The other received HTTP 409 with `version_conflict`, including on retry. Replaying the committed version 2 envelope still returned its version 2 receipt while version 3 remained installed. |
| Submit the first project's signed file to a second frozen project with its own deployment credential | HTTP 403. Readback confirmed that the second project's schema, history and existing row were preserved. |

The PostgreSQL-backed Go suite passed all 134 tests and subtests. The HTTP server, release verifier and signing CLI also passed with the race detector. `go vet ./...`, the existing signing acceptance command and the existing record-write replica recovery drill passed. The recovery timings cover a client selecting a healthy local replica with the original database online.

The rebuilt preview returned the same release recovery instructions through HTTP and read-only MCP. Its original database container, product schema and sample product readback were preserved. The core was healthy on `127.0.0.1:8080`.

[Raw measurements](release-recovery.json) · [Reproduce](../tests/README.md#signed-release-recovery-across-replicas) · [Deployment and recovery instructions](../docs/releases.md#apply-the-signed-file)

## Portable import recovery

On revision `0a3d6f7`, an editor imported an archive into a version-zero destination despite an active passkey login ceremony started through its public API. The response was HTTP 200 and the project advanced to version 1. Independent database-backed HTTP regressions showed the same admission for active OAuth and phone challenges. An expired email challenge caused the opposite result, HTTP 409 on an otherwise eligible target.

The corrected import checks users and unexpired email reservations, OAuth states, phone challenges and passkey ceremonies after acquiring the relevant database locks. It keeps the destination's authentication state and SMS usage counters. The baseline lock test also observed that an import waiting for the upload capacity lock had already blocked inserts into the attachment table. Import now acquires capacity before locking that table. The upload transaction completed, the competing import returned `409 target_not_empty`, and only the separately uploaded file remained on the version-zero target.

Two end-to-end runs used fresh PostgreSQL 17 databases, two local core processes and three projects. Each run observed these results.

| Operation | Result |
| --- | --- |
| Start an anonymous passkey sign-in, then attempt the import | HTTP 409 with `target_not_empty`. The stored ceremony fingerprint, empty export and version-zero schema matched their original values. |
| Move just that fixture ceremony's expiry into the past using SQL and submit the archive again through HTTP | The destination installed version 1 with two rows and one attachment. |
| Import on an independent empty destination, drop the successful HTTP response, then kill the serving process | A surviving process verified the schema, the two related rows including a decimal value, and all 33 attachment bytes. In the archived run, these reads completed 15.995 ms after requesting termination. |
| Resubmit the same archive | HTTP 409 with `target_not_empty`. The audit log contained a single import event and the re-export matched the source archive. The frozen source's schema, history and exported data remained intact. |

The identity-family regressions use synthetic rows in a disposable database to cover expiry and admission for each family. The passkey start in the recovery drill uses the HTTP API. The drill covers application process loss with the database online. Operators should drain active sign-in requests before a cutover because some providers complete an external exchange after consuming a challenge.

All 141 PostgreSQL-backed Go tests and subtests passed. The HTTP server, store, files and identity packages passed with the race detector, and `go vet ./...` passed. The existing HTTP transfer round trip also passed. The rebuilt preview was healthy on loopback with the original database container. Its existing product schema and sample row matched the pre-update digest, and HTTP and read-only MCP returned identical transfer instructions.

[Measured results](import-recovery.json) · [Reproduce](../tests/README.md#import-recovery-with-pending-sign-in-and-lost-confirmation) · [Transfer instructions](../docs/transfer.md)

## Isolated project pricing functions

The schema compiler accepts bounded integer expressions. The kernel validates the complete expression, including untaken branches, before applying a definition. A fresh Linux worker process interprets each admitted call. The price example owns the unit price of 125 minor currency units and the positive-quantity rule on the server. A dedicated function key can send a quantity and obtain a quote.

| Local check | Observed result |
| --- | --- |
| Request an undeclared capability, exceed the expression source budget, or supply two competing implementations | Each schema plan returned HTTP 400 with its own policy code. The installed revision and data stayed intact. |
| Plan adjacent unconditional updates to the same row with contradictory fixed field values | HTTP 400 with `workflow_conflict`. This check covers provable adjacent contradictions in supported scalar fields. Project-specific business rules still need explicit declarations. |
| Submit zero to a guarded pricing expression or trigger integer overflow | HTTP 422 with `function_precondition` or `function_arithmetic`. A subsequent valid invocation succeeded. |
| Cross project or function boundaries | All four unauthorized requests returned HTTP 403. A direct change to a frozen definition returned 409. A signed release replaced a frozen WebAssembly implementation with an expression and the same scoped key received the new result. |

Two frozen projects on one loopback API process shared the worker capacity limit. Across 128 synchronized bursts of 8 requests, 258 calculations completed with verified values and 766 calls received `429 worker_busy`. Each tenant completed 129 calculations. P95 latency for successful invocations was 11.514 ms and 11.614 ms respectively. The burst phase lasted 1.154 seconds. Both tenants succeeded after the burst and both existing records were preserved. Each API process admits one active invocation per project and two total. These short measurements describe overload handling on this host.

The PostgreSQL-backed Go suite passed 224 tests and subtests. The HTTP server, formula compiler, worker boundary, workflow and worker executable packages passed with the Go race detector. `go vet ./...` passed.

[Raw measurements](function-policy.json) · [Reproduce](../tests/README.md#function-policies-and-pricing-quotes) · [Authoring guide](../docs/worker.md)

## Isolated function worker interruption

On revision `cb42c04`, both a missing configured worker executable and the unexpected loss of a running worker returned HTTP 422 with `function_failed`. The supervisor now returns `503 worker_unavailable` when launch fails, the child cannot establish its required isolation, or the child receives SIGTERM or SIGKILL before the deadline. The HTTP response carries a short error code without the executable path or OS error. Repeated interruptions warrant checking host resources.

The HTTP drill ran on fresh PostgreSQL instances with two frozen projects and native Linux processes. The archived run recorded these results.

| Condition | HTTP and recovery observation |
| --- | --- |
| Temporarily remove a private copy of the configured executable | 503 `worker_unavailable`. The next calculation succeeded after the file was restored at the same path. |
| Interrupt the verified direct child during a long-running function | 503 `worker_unavailable`. The process exited and was reaped. Both tenants had completed subsequent correct calculations 13.543 ms after the signal. |
| Let the same computation reach its wall deadline | 422 `function_timeout` after 1003.319 ms. A simultaneous same-project call received 429 `worker_busy`. The other frozen project's call returned 200 while the first worker was still alive. |
| Inspect the projects after recovery | Both original rows and frozen schemas matched their initial values. Cross-project invocation returned 403. The core remained healthy throughout the follow-up checks. |

The PostgreSQL-backed Go suite passed 234 tests and subtests. The server, worker supervisor, formula, workflow and worker executable packages passed the race detector. `go vet ./...` passed. A Linux subprocess test also verified refusal to execute when isolation setup was denied.

The rebuilt loopback preview retained the original database container. The existing product schema and sample row matched the pre-update digest. HTTP and read-only MCP returned identical function recovery instructions.

[Observed results](worker-recovery.json) · [Reproduce](../tests/README.md#function-worker-loss-and-recovery) · [Function diagnostics](../docs/worker.md#function-diagnostics)

## Project function invocation through HTTP and MCP

A client installed the documented price function, froze the project and invoked it with a key scoped to `function:quote`. Both HTTP and MCP returned 375 for three units and `422 function_precondition` for zero. The key received HTTP 403 when calling another function or listing project keys. A direct schema edit on the frozen project returned HTTP 409.

[Observed results](function-quote.json) · [Reproduce](../tests/README.md#function-policies-and-pricing-quotes) · [Function guide](../docs/worker.md)

## Client disconnect during function execution

On revision `03e157d`, closing an authorized HTTP connection stopped the active worker, but a project editor could see only the aggregate handler error count. The current API also exposes `function_cancellations_since_start` for each project on each core process. The existing error total continues to include those requests.

The recorded run used a disposable PostgreSQL instance, two frozen projects and a one-second worker deadline. In three trials the client closed its connection while its worker was running. The worker exited and was reaped within 0.239–0.391 ms of the disconnect. The same project completed a fresh invocation within 5.244–9.827 ms of the disconnect. The neighbouring project returned HTTP 200 during every active invocation. Cancellation counts rose to three for the caller and stayed at zero for its neighbour. A connected control call returned `422 function_timeout` after 1,004 ms. Both projects retained their schemas and seed rows, and their audit entries matched the admitted calls. These are loopback timings on this host.

The PostgreSQL-backed Go suite passed 234 tests and subtests. Race checks passed for the server, worker supervisor, formula, workflow and worker executable packages. Two TypeScript SDK transport tests passed, as did strict type checking and `go vet ./...`. A frozen pricing function again returned 375 through both HTTP and MCP. The rebuilt local preview retained its original database and store data.

[Measurements](function-disconnect.json) · [Reproduction commands](../tests/README.md#client-disconnect-during-function-execution) · [Function guide](../docs/worker.md)

## WebAssembly signature checks before publication

Revision `04df206` accepted a change declaring two arguments for a valid doubling module that exports `run(i64) -> i64`. Both planning and applying returned HTTP 200, and the installed revision advanced from 1 to 2. The online compiler now has an isolated worker compile the proposed bytes and verify the exported signature. This phase finishes before the module is instantiated or called. Projects can still test the business result by invoking the accepted function in development.

| Public API check on disposable PostgreSQL | Observed outcome |
| --- | --- |
| Submit the mismatched declaration to plan, apply, fresh portable import and a correctly signed production update | Each returned HTTP 400 with `function_abi_mismatch`. The frozen source stayed at revision 1 and its original scoped call still returned 42. The import destination stayed at revision 0. |
| Submit a valid update signed for the same base | HTTP 200 at revision 2. The added function returned −14 for −7. A valid module containing an infinite loop also passed compilation. |
| Open the previous core's development project on the current core and freeze it | The first freeze rejected the existing mismatch. Correcting the argument count preserved the module bytes and seed row. The following freeze succeeded and the function returned 42. |
| Pair the current core with the previous worker executable | Plan and apply of a correct new WebAssembly definition returned `503 worker_unavailable` and the project stayed at revision 0. A second frozen project successfully invoked its integer expression. |

All 249 PostgreSQL-backed Go tests and subtests passed. The server, worker supervisor, formula, workflow and worker executable packages passed race testing. `go vet ./...` passed. The HTTP disconnect and HTTP/MCP pricing regressions passed. In the rebuilt private preview, the packaged worker accepted the single-argument signature and rejected the two-argument declaration. The original database container, store schema and sample product were preserved. HTTP and MCP returned identical function guidance.

[Recorded results](function-preflight.json) · [Reproduction commands](../tests/README.md#webassembly-signature-checks-before-publication) · [Module authoring guide](../docs/worker.md#publish-a-webassembly-module)

## Function calls during a signed rollout

On revision `fb356c3`, an admitted calculation used its original definition even when a release committed before the response. Both the old and new formulas returned zero for input zero. The client could not attribute those identical responses to a revision. The HTTP API now includes `Nexus-Definition-Version` on each successful invocation. It obtains the version from the same database snapshot that supplied the function.

Two local API processes used the same disposable PostgreSQL instance and one frozen project's scoped key. Each process admitted a call to a formula that doubled its input. The fixture held both calls at worker startup until a signed update that tripled the input was acknowledged. The held calls returned 6 for 3 and 14 for 7, both with revision 1. A fresh call on the first replica returned 9 for 3 with revision 2 while the second replica still had its old call in progress. Input zero returned zero under both revisions, with the respective version visible in each response.

A competing signed update requiring WebAssembly validation received `429 worker_busy` while its local slot was occupied. After the formula update committed, retrying the competing update returned `409 version_conflict`. Replaying the accepted update returned its existing receipt. Both replicas reported one new revision and retained the seed row.

In a second frozen project, one client per replica called the function through six signed formula changes. All 268 invocations returned HTTP 200 and the version header agreed with the calculation on every call. Of these, 98 finished before the release request was sent, 26 overlapped that request, and 144 started after acknowledgement. Every post-acknowledgement call used the new revision. Local invocation latency was 6.786 ms at P50, 13.134 ms at P95 and 16.820 ms at P99. The archived run used the executables extracted from the rebuilt Docker image and ran them as native processes against the disposable database.

The PostgreSQL-backed Go suite passed 249 tests and subtests. The server, worker supervisor, formula, workflow and worker executable packages passed race testing. `go vet ./...` passed. The existing HTTP and MCP pricing clients still returned 375 for a quantity of three. The loopback preview retained its original database container, product schema and sample row. HTTP and MCP both served the updated function guide.

[Recorded results](function-rollout.json) · [Reproduction commands](../tests/README.md#function-calls-during-a-signed-rollout) · [HTTP header semantics](../docs/worker.md#identify-the-revision-used-for-a-calculation)

## Worker lifetime after API process loss

On revision `38c4d1f`, killing an API process disconnected its caller. Its Linux worker continued until its own deadline, with exit status 1 observed 971.941 ms after the signal. A planned stop also disconnected a caller already waiting for a function result. The API exited with status 0 while its worker was still alive. A separate admitted short request lost its connection before receiving its result.

The supervisor now requests a Linux parent-death signal for its unprivileged direct child. It keeps the thread that starts the worker alive through the wait. For planned stops, the HTTP server stops accepting new connections and waits up to 15 seconds for active handlers before closing its remaining connections. Compose grants it 20 seconds to stop.

The recorded run used the core and worker executables from the rebuilt Docker image, running them against disposable PostgreSQL. The fixture observed CPU use in the specific child before signaling its issuing core. It checked the child's actual exit status through a pidfd. The elapsed time to observing exit is an upper bound.

| Condition | Client and worker observations |
| --- | --- |
| Issuer killed during an invocation | The connection closed. The exact worker received `SIGKILL` and exit was observed within 3.487 ms of signaling the issuer. |
| Call to the surviving replica | A new scoped call for the same project returned HTTP 200 within 10.205 ms of the signal. By 15.925 ms the second project's call had also succeeded. The client addressed the surviving replica directly. |
| Planned stop during a long invocation | The client received the ordinary `422 function_timeout` after 1,013.681 ms. The API reaped the worker and exited with status 0. An uninterrupted control call on the peer reached the same timeout after 1,006.423 ms. |
| Planned stop during a short invocation | The client received HTTP 100, sent the request body after the listener refused new connections, and received HTTP 200 with result 42 and definition revision 1. |

Both frozen schemas and their original rows were intact. The surviving replica denied cross-project use of a scoped credential with HTTP 403. Its audit entries matched the admitted calls for each tenant. The PostgreSQL-backed Go suite passed 249 tests and subtests. Race checks passed for the server, worker supervisor, formula, workflow and worker executable packages. Separate client-disconnect, module preflight and HTTP/MCP pricing regressions passed. Both pricing clients returned 375 for three units.

The loopback preview was updated in place. The database container retained its identity, the canonical product schema and sample row matched their pre-update digest, and HTTP and MCP served the same shutdown guidance.

[Recorded results](function-parent-loss.json) · [Reproduction commands](../tests/README.md#worker-lifetime-after-api-process-loss) · [Operator guide](../docs/worker.md#stopping-an-api-instance)

## Signed module update interrupted before commit

On revision `f4f4b5a` a signed no-op returned HTTP 200, retained version 1 and left schema history unchanged. A GET for that exact accepted manifest returned HTTP 404 because there was no receipt lookup route. Resubmitting the envelope returned its receipt. Resubmission can also apply a previously uncommitted change, so it could not serve as a passive check.

A project editor or deployer can now send `GET /v1/projects/{id}/releases/{sha256}` with the digest from the signed envelope. A read-only PostgreSQL transaction looks up that manifest in the target project's receipts. Tests covered two distinct no-op manifests at the same version, a later installed revision, replacement of the signing key, malformed digests, scoped OpenAPI discovery and another project's credential.

The release drill ran the three executables extracted from the rebuilt Docker image against two frozen projects on disposable PostgreSQL. The signed file changed the primary project's function and added a nullable column. A sibling API remained available throughout.

| Interruption or control | Observed result |
| --- | --- |
| Issuer killed at validator input | The real worker had read all 103 bytes of its validation request and was awaiting EOF before compilation. Its caller lost the connection. The worker received `SIGKILL` and its exit was observed within 0.784 ms of signaling the issuer. |
| Issuer killed after validation and provisional schema changes | PostgreSQL showed the same transaction holding the application's table DDL lock and waiting on the fixture's receipt-table lock. A peer read the receipt and received HTTP 404 while that writer was pending. After the issuer was killed, the proposed column remained unavailable. |
| Surviving replica after each interruption | The receipt was absent, the original row and version history matched their snapshots, and input 7 still returned 8 at version 1. Neither the release nor schema application audit count advanced. The neighbouring project's version, data and function remained intact. |
| Identical file retried on two replicas | A peer again received HTTP 404 while a writer was pending. This time the writer was allowed to commit. Both deploy requests returned HTTP 200, one installed version 2 and one returned its replay receipt. One schema revision and one release audit event were added. Both replicas then returned the version 2 receipt and calculated 14 for input 7. The new field accepted a write on the original row. |

The existing release-replay, function-rollout and worker-lifetime drills also passed using the rebuilt image executables. The PostgreSQL-backed Go suite passed 250 tests and subtests, with race checks passing in the server, function supervisor, formula, workflow and worker executable packages. `go vet ./...` passed. After updating the loopback preview, the database container retained its identity and the store's projected schema and sample row matched their pre-update digest. HTTP and MCP served the updated release guide. The existing preview project's deploy credential also received the structured HTTP 404 response for an unknown digest and its definition stayed unchanged.

[Recorded results](signed-validation-recovery.json) · [Reproduce](../tests/README.md#signed-module-update-interrupted-before-commit) · [Read a receipt](../docs/releases.md#check-a-deployment-after-a-lost-response)

## Session checks and logout behind a shared backend

Two frozen projects shared the same loopback source IP on a single API process backed by disposable PostgreSQL. Each had a verified password account, two independent sessions and an owner-only note. The setup replica handled registration so that the measurement started with empty request counters. Project A sent 72 consecutive authenticated profile requests. Project B then attempted a password login and signed out one of its sessions.

| Observation | Previous image (045ee66) | Updated image |
| --- | --- | --- |
| Project A, 72 profile reads | 60 succeeded and 12 received HTTP 429 in 102.810 ms | All 72 succeeded in 118.349 ms |
| Project B, password sign-in and logout | Both received HTTP 429 | Both returned HTTP 200 |
| Next private note read using the session submitted for logout | HTTP 200. The refused logout had left the session active. | HTTP 401. The other session of the same account read the note with HTTP 200. |
| Same two sessions after 61 seconds on the same process | Both could still read the note and their profile | The revoked session still received HTTP 401 on both paths. Its sibling received HTTP 200. |

On the updated image, setting A's quota to three admitted exactly three profile reads. The fourth read and subsequent ordinary record reads returned HTTP 429 with `rate_limited` and `Retry-After: 60`. B could still read its own profile and record. A could sign out at quota and its revoked credential received HTTP 401 immediately. Raising A's quota restored reads for its other session.

Each API process enforces the project quota on verified profile reads and the ordinary data routes. Failed or outstanding profile lookups occupy one of 60 source-IP slots in a fixed minute. Logout has a separate 60/minute source-IP allowance. The ordinary sign-in guard and the outer IP limit still apply. These measurements exercise access and revocation under specific traffic, and do not establish sustained capacity.

The independent ebook marketplace also completed its existing six-account scenario without the prior 60.2-second pause. A temporary copy removed only the unconditional delay and changed its reported value to zero. The 79 recorded gateway responses and 28 direct responses included no HTTP 429. Two buyers obtained the expected EPUB bytes, repeat settlement produced one entitlement per purchase, and a revoked session received HTTP 401 from the gateway. The merchant was a loopback simulator. The marketplace's trusted backend maps sessions to application roles and checks download entitlements. Its project definition and business code were unchanged. The distributable fixture repeated these checks with its default delay set to zero. Its timed scenario took 0.611300 s, excluding setup. The optional `--legacy-pacing` switch retains the old wait for earlier replicas. [Bookstore results](ebook-session-budget.json)

All 253 PostgreSQL-backed Go tests and subtests passed. Six packages passed Go race detection, including the HTTP server and identity service, and `go vet ./...` passed. After replacing the loopback API, the database container retained its ID. The store's projected product schema and sample row matched their pre-update digest. HTTP and read-only MCP returned the same updated auth guide.

[Previous measurement](session-budget-baseline.json) · [Updated image measurement](session-budget.json) · [Repeat the session drill](../tests/README.md#session-lookups-and-logout-from-a-shared-source) · [Authentication guide](../docs/auth.md)

## Logical restore and end-user access

Restoring an older backup with the previous script reactivated both a logged-out session and a spent email link. The updated `ops/restore.sh` clears all five transient identity tables in every active or archived project before declaring recovery complete. On the isolated restored API, those credentials received HTTP 401 and new password logins read the original private notes. A separate inventory test verified that inconsistent tenant storage stops the recovery database. Use the updated operator scripts from the source archive when restoring a logical backup.

The complete PostgreSQL-backed Go suite passed 253 tests and subtests. Race detection passed in six packages and `go vet ./...` passed. The six-account ebook marketplace completed its 79 gateway and 28 direct checks on the rebuilt image. After updating the local preview, its database container, projected product schema and sample row were preserved, and HTTP and read-only MCP served the same recovery guide.

[Measured comparison and limits](recovery.md#end-user-sessions-after-logical-restore) · [Operator procedure](../docs/backup.md#end-user-access-after-logical-restore)

## Named roles for verified accounts

Projects can opt in with `"session_access": "assigned_role"`. The editor assigns one declared data role to a verified account UUID. In this mode an account starts with no data grants. Data reads and writes use the current assignment, including when the account keeps its existing session across API replicas. PostgreSQL applies both the grant's row predicate and the account's ownership clause when the resource declares an owner. Ordinary projects retain their previous owner-session behavior.

| Request or state transition | Observed through the shipped Linux image |
| --- | --- |
| Previous core | The editor assignment path returned 404. A seller session could read an owned unpublished listing and could not use the role's ownerless catalog grant. |
| Seller grant on a frozen marketplace | The seller read two eligible owned listings, had the declared field projection and could access the released catalog. A second seller read only their own listing. A relationship to another user's imprint was absent from the joined result. |
| Change and revoke on another replica | Switching to reviewer narrowed fields. The seller's previous pagination cursor returned 400 and an earlier seller write replay returned 403. After revocation the existing session received 403 and its resource schema and OpenAPI data paths were empty. The neighbouring project and the other seller still worked. |
| Replay after an editor changed the row | A projected PATCH receipt returned 404 after the record left the grant's row predicate. A POST receipt returned 404 after the record moved to another owner. Restoring eligibility returned the original receipt without another write. |
| Mixed-version API traffic | An API from the previous release returned 500 on the opted-in project's protected data, and 200 on its separate legacy project's owned record. The tagged active state prevents old replicas from falling back to a broader owner-only policy. Upgrade all serving replicas before enabling the mode. |
| Five signed policy changes | Narrowing fields took effect on an existing session. Deleting and reintroducing an alias left the account unassigned, even after API restart. Disabling the mode restored legacy owner access. Re-enabling it required a new grant. Six history entries retained the public definition format and a new portable import carried no user assignments. |

The independent six-account ebook marketplace exercised a direct reviewer session. It saw two, one and then zero pending shops as the owner approved them. An ordinary buyer and the same reviewer session after revocation both received HTTP 403. The scenario completed 79 gateway and 36 direct HTTP requests. Both buyers downloaded the expected EPUB files after confirmation by the local merchant simulator.

Python, TypeScript and stdio MCP clients each read, assigned and revoked a role on a frozen project through the same API. The end-user credential received 403 on all three administrative operations. Read-only MCP exposed the lookup and refused both mutations.

During a separate seven-second run, 16 clients offered 250, 600 and 1,000 reads/s against two replicas. All 666 target reads started after the revoke acknowledgement and before re-grant returned 403. All 1,236 target reads started after the new grant's acknowledgement returned the expected scoped row. Every neighbour read returned its own projected data. The generator completed 4,638 of 4,700 scheduled requests and skipped 62 arrivals in the middle stage. The last three-second stage completed all 3,000 scheduled reads, with a P95 of 9.214 ms. Across the full ramp the P50/P95/P99 were 4.370/9.792/20.717 ms. Requests already in flight during a transition are counted separately. [Load and revocation results](session-role-traffic.json)

All 267 PostgreSQL-backed Go tests and subtests passed. The eight-package race run, `go vet ./...` and the stdio MCP protocol tests passed. The previous bookstore fixture and the logical session-restore drill also completed with the new image. The database container and store projection were preserved during the private preview upgrade, and its HTTP and MCP account-role recipes matched.

[Role setup and HTTP contract](../docs/account-roles.md) · [Reproduction commands](../tests/README.md#named-roles-on-verified-account-sessions) · [Previous core](session-roles-baseline.json) · [Scoped access and mixed versions](session-roles.json) · [Signed changes](session-role-updates.json) · [Client results](account-role-clients.json) · [Bookstore results](ebook-account-roles.json)

## Reconcile verified account roles after a logical restore

The previous release could reauthorize a reviewer revoked after backup when that person signed in to a recovered marketplace. Using a backup taken by that release, the current restore held the historical memberships of the reviewer and two buyers, including one in an archived neighboring project. After checking the source, the recovered editor dismissed the reviewer and confirmed both buyers. On their existing fresh sessions, the reviewer received 403 and each buyer saw only their own released receipt. Only the project editor could inspect the recovery list. Python, TypeScript and read-only MCP accessed the paginated endpoint using that credential. [Recovery results](recovery.md#named-account-roles-after-logical-restore) · [Client verification](restored-account-roles-clients.json)

The independent ebook marketplace completed registration and assigned data roles for six accounts, approved two sellers, settled two distinct test orders through its local merchant simulator and verified both purchased EPUBs. The unchanged marketplace ran on the core executable extracted from the release image. The signed-update gate also passed through policy narrowing, alias retirement, restart and changes of session mode.

With two API replicas, two frozen projects and four accounts, the seven-second read campaign completed 4,645 of 4,700 offered requests. The client skipped 55 scheduled arrivals. The 717 responses with HTTP 403 occurred within the expected permission transitions. The three-second stage offered 1,000 reads/s, completed 2,972 reads and measured a P95 of 11.939 ms for dispatched requests. No unexpected authorization results were observed. These short local stages measure the tested workload. [Traffic data](restored-account-roles-traffic.json)

All 272 Go tests and subtests passed against disposable PostgreSQL, including the audit-write failure, five concurrent confirmations, and retiring and reintroducing aliases with pending reviews. The race detector passed across eight packages. Go vet, three MCP protocol tests and two Node SDK tests also passed.

The live loopback preview was recreated from the release image while retaining its original PostgreSQL container. Its health check passed, its stored product and schema response matched the pre-update digest, and its HTTP and MCP role instructions agreed. Operators should deploy the updated restore scripts alongside the core. Before reopening a recovered installation they need current approval records and a separate reconciliation of historical service credentials. [Operator procedure](../docs/backup.md#end-user-access-after-logical-restore)

## Project service credentials after a logical restore

A backup from `15b6bff` predated revocation of two project keys and rotation of a third. Replaying it with the previous scripts restored all three credentials. On the candidate, the former editor, reader and deployment key each received HTTP 403. The default removed every historical project key. In another restore the operator selected five current key IDs and roles from an independent source. The retained catalog key could read only published book titles, and the archived neighbor remained inaccessible until private reactivation. Replaying the main store's original provisioning request did not return its retired credential pair. [HTTP comparison](recovery.md#service-keys-revoked-or-rotated-after-backup)

A recovery operator could issue an editor for a project left without one. Two concurrent requests for the same project produced one working credential. The winning editor issued and revoked a catalog key through the ordinary project API. After a replacement editor revoked the first one, retrying its receipt left the revoked credential inactive.

The candidate also passed the session and account-role restore drills, whole-instance recovery with a 1 MiB attachment, vault-key pinning, and signed release trust reconciliation. The independent ebook marketplace registered six accounts and verified both purchased EPUBs using its local payment simulator. On disposable PostgreSQL, 272 Go tests and subtests passed. The race detector passed across eight packages. Go vet, three MCP protocol checks and seven host-side inventory and receipt tests passed. The receipt tests covered interruption by a full disk before publication. The loopback preview served the same store product and schema as before the rollout. Its HTTP and MCP copies of the `restore-keys` instructions matched.

Deploy the operator scripts from the source archive with the runtime image. Physical recovery and nonstandard global PostgreSQL memberships have separate operational requirements. [Operator instructions](../docs/backup.md)

## Marketplace permissions under load during a role change

Two API replicas served two frozen tenants. Each response with HTTP 200 had to contain the authorized seller’s title and no other fields or rows. One tenant revoked and regranted its seller role during the ramp. Requests dispatched after the revocation acknowledgement and before the regrant returned 403 in that tenant. The neighboring tenant continued to return its own title. No unexpected authorization results occurred in these four independent runs.

| Offered reads/s in final stage | Client connections | Completed out of scheduled | Skipped before dispatch | HTTP 200 / expected 403 | P50 / P95 / P99 of dispatched reads (ms) |
|---:|---:|---:|---:|---:|---:|
| 1,000 | 16 | 2,832 / 3,000 | 168 | 2,570 / 262 | 5.730 / 11.933 / 55.857 |
| 2,000 | 16 | 4,183 / 6,000 | 1,817 | 3,912 / 271 | 10.020 / 17.578 / 26.467 |
| 2,000 | 32 | 5,338 / 6,000 | 662 | 4,820 / 518 | 14.739 / 28.183 / 43.848 |
| 2,000 | 64 | 5,389 / 6,000 | 611 | 4,861 / 528 | 30.423 / 55.820 / 70.206 |

Stages lasted three seconds after two short warm-up stages. Moving from 32 to 64 connections dispatched 51 additional reads at the highest offered rate and increased measured P95 from 28.183 to 55.820 ms. These single-host measurements include concurrent project permission checks. The report also records process CPU, RSS, results per replica and requests in flight during each permission change. [Traffic measurements](restored-passkeys-role-load.json) · [Reproduction](../tests/README.md#named-roles-on-verified-account-sessions)

## Mixed reads and inserts on the updated release

One frozen project served 70% point reads, 20% ten-row lists and 10% inserts over 64 local connections. Three 20-second windows shared the same data and process. The host CPU quota was four cores. Latency includes time spent in the client queue, and throughput includes drain time.

| Offered/s | Successful/s | HTTP 200 | Skipped before dispatch | P50 / P95 / P99 (ms) | Peak sampled project DB connections |
|---:|---:|---:|---:|---:|---:|
| 500 | 499.88 | 10,000 | 0 | 1.678 / 7.040 / 36.731 | 9 |
| 1,500 | 1,495.36 | 29,917 | 83 | 3.350 / 48.025 / 126.282 | 9 |
| 3,000 | 2,282.39 | 45,830 | 14,170 | 76.413 / 137.141 / 176.246 | 8 |

All 85,747 dispatched requests returned HTTP 200. The highest stage offered 60,000 operations and the generator skipped 14,170 of them. A subsequent HTTP scan across 86 pages found 8,560 unique rows, matching the count of 8,559 acknowledged inserts plus the verified seed row. After 40 seconds idle the process still served the seed, and the project had zero sampled database connections. Project creation took 176.715 ms and schema planning, application and verification took 31.861 ms. File, payment and WebAuthn operations were outside this workload. [Process, connection and latency measurements](restored-passkeys-mixed-load.json) · [Reproduction](../tests/README.md#restore-a-bookstore-after-a-passkey-has-been-revoked)

## One SMS budget across replica time zones

Two API processes served the same frozen bookstores using one private PostgreSQL instance and one TLS verification gateway. Each store allowed one SMS start per hour. The clients used two distinct phone numbers per store, sent first through opposite peers and redeemed each successful challenge through the other peer. A database observer recorded the actual project runtime login and time zone when each challenge was created.

| Database and API versions | First and second start per store | Sends recorded per store |
|---|---|---:|
| Previous release `22db194`, UTC and Asia/Kathmandu | 200, 200 | 2 |
| Updated release, UTC and Asia/Kathmandu | 200, 429 | 1 |
| Updated database, previous UTC API and updated Kathmandu API | 200, 429 | 1 |
| Updated database, previous API with a later local hour and updated UTC API | 200, 429 | 1 |

At 23:03 UTC, the previous release stored the start of Kathmandu's quota hour as 22:15 UTC and the other peer's hour as 23:00 UTC. In the store that started in Kathmandu, the second peer's cleanup removed the first row. The provider had received both requests. The additional comparison put the older API's hour at 23:01 UTC on a store already charged at 23:00 UTC. The migrated database kept the 23:00 UTC row and refused the second send.

Each of the three updated configurations also raced two numbers for the first slot of a third store. There was one HTTP 200, one 429, one pending challenge and one send. Eight further concurrent starts returned 429 without producing another challenge or message. The shopper could use the winning session on either replica. A session presented to the other store was refused.

A separate rolling upgrade started with two sends already recorded against a limit of three. Both API versions paused further starts on that store through the measured part of the migration hour. The saved balance stayed at two. An existing challenge still verified and the original session opened the shopper's private receipt. Stores with empty ledgers used their shared slots immediately.

For the first upgrade, route project creation to the updated deployment and pause old SMS writers until project migration completes. Use the same configured send limit on every replica. The database now accounts in UTC even when a replica uses another session time zone. The provider counters in these tests count requests to a local verifier. [Operator guidance](../docs/auth.md#phone) · [Reproduction](../tests/README.md#sms-quotas-on-replicas-with-different-time-zones) · [Machine-readable observations](sms-replica-quotas.json)

All 282 Go tests and subtests ran on disposable PostgreSQL and passed. The race detector passed on eight packages. The independent ebook marketplace completed its six-account scenario on the shipped Linux executable. Logical recovery from the previous release preserved the two-store SMS limit with both versions of the API. The recovery inventory also stopped on malformed quota trigger metadata and retained legitimate fractional-offset legacy balances. The updated preview kept its original database, store schema and product. Its HTTP and MCP recovery instructions agreed.

A previous API request was already waiting in a PostgreSQL transaction at 2026-11-30T23:59:57.822186+00:00. It acquired the phone lock just after the UTC boundary, after waiting 2379.078 ms. That same transaction created the new challenge, consuming the new hour's single slot. The updated peer refused the next request and the original buyer's private receipt remained accessible. A separate same-hour control used two slots and verified the same request path. [In-flight test](../tests/README.md#a-phone-verification-transaction-already-waiting-at-the-utc-boundary)

Real HTTP restores also exercised a first-time UTC migration that began before the source cutoff hour ended and completed after it. [Recovery results](recovery.md#restoring-a-legacy-tenant-across-a-utc-hour-boundary)

## Signed book prices under traffic

On December 1, three fresh local installations each ran two API replicas and two frozen bookstores on PostgreSQL. Four concurrent clients submitted six baskets while the primary store replaced its quantity discount by signed release. Every successful quote matched an independent integer calculation for the revision in its response header. Each replica returned the updated primary price for every request started after acknowledgement. The neighboring store kept its original definition and prices.

| Installation | Successful quotes | HTTP errors during rollout | Release acknowledgement | Quote P50 / P95 / P99 |
|---|---:|---:|---:|---:|
| 1 | 99 | 0 | 23.587 ms | 6.871 / 12.447 / 32.278 ms |
| 2 | 96 | 0 | 23.329 ms | 7.286 / 12.909 / 29.602 ms |
| 3 | 101 | 0 | 19.578 ms | 7.094 / 11.276 / 24.827 ms |

Two books priced at 299 minor units gave a total of 598 before the change and 479 afterwards. Three books went from 808 to 718. During a second signed revision restoring the original formula, the fixture held an admitted quote in its native worker. Another quote on that project's occupied worker returned 429. The neighboring store on the same replica returned 932, and the other replica returned the restored total of 808. Terminating the held worker returned 503 without a price or version. A fresh request on the original replica returned 808. Both signed replays preserved the existing revisions and all eight catalog rows survived each run. These measurements cover server-side quotes using catalog prices supplied by the calling backend. Checkout and settlement have separate contracts.

The previous release accepted five ambiguous spellings or repetitions of the function argument member. Three duplicate cases selected the later amount of 375. After correction, all five returned `400 invalid_arguments` with zero new function admission events. Five valid input cases, including the signed 64-bit limits, still succeeded. The offline worker's command-line entry point also rejected the repeated member.

[Pricing measurements](book-price-release.json) · [Argument validation before and after](function-arguments.json) · [Reproduce](../tests/README.md#signed-pricing-updates-and-worker-interruption)

## Standalone Flask pricing service

The first standalone export target packages selected expression functions from a frozen project. A temporary bookstore defined a catalog, a quantity discount, a fee and a third, unselected function. Two exports using a live editor request and a saved schema produced byte-identical files. The generated service contained the two selected functions. The source database row, catalog field, third function and source credentials were absent from the bundle.

The test stopped the source API, confirmed that its listener closed, removed its private PostgreSQL container, deleted the saved schema and started the exported service. All 19 HTTP cases agreed with the source, including price and fee, signed 64-bit limits, checked overflow, rejected quantities, exact input envelope, 4096-byte body limit, cross-function permissions and success-only revision headers. The same 19 passed after a Flask restart. Five additional checks exercised missing and source credentials, inaccessible projects/functions and the unavailable catalog route. A deterministic corpus of 1,942 expressions, arguments and expected errors compared the Python evaluator against the Go implementation.

The downloadable example was exported from the frozen `examples/price-function` project. It contains five files and obtains a fresh operator key at startup. The documented Flask CLI returned 375 for three books at 125 minor units after the source was stopped. The application test also observed HTTP 422 for zero quantity. The example was exercised on Linux with Python 3.12 and Flask 3.1.3. Server authentication, TLS ingress, traffic limits and release of this new service are configured independently.

On the final image, three further signed-price runs completed 303 quotes with zero ordinary rollout errors. They also passed the worker interruption and replay checks. All 283 Go tests and subtests passed against a disposable PostgreSQL instance, race checks passed in eight packages, and 14 standalone target unit tests passed. Loopback HTTP and MCP returned the new export guide. The preview's existing database, projected store schema and sample product survived the update.

[Measurements and HTTP outcomes](standalone-flask.json) · [Reproduce](../tests/README.md#standalone-flask-expression-export) · [Export a frozen function](../docs/standalone-flask.md)

## Standalone Flask catalog for publishers and sellers

A frozen bookstore contained seven books. A named catalog key could read four published titles with their IDs and prices. Two verified seller sessions were assigned a named role. Each could read its own three books, including its draft and seller notes. The native database applied both the role policy and row ownership before the exporter received any rows.

The source, detached Flask service and restarted Flask service each passed the same 55 checks. The fixture verified field selections, individual records, missing or invisible books, pagination and scope isolation. Both source API processes and the private database were gone during detached and restart checks. Withdrawing a seller role on the source blocked a fresh export. The existing copy kept its independent access policy, and rejected the old seller key after standalone key rotation and restart. A catalog write returned HTTP 405.

Source admission passed 13 refusal controls. Exactly 2,000 authorized rows or 8,388,608 response bytes succeeded. One extra row or byte returned HTTP 413 and an error envelope. The neighboring scope remained available. Twelve full snapshots observed matching editions on the first and last book during 27 committed two-book updates. The test inserted one future, unsupported policy member into a separate project's stored definition to verify that HTTP returned 409. Restoring its original definition restored the original snapshot.

The Python and TypeScript SDKs received identical snapshot bytes from the source. Native reads and the detached service agreed on both signed 64-bit boundaries, an exact decimal price string, a nested 45-digit integer, a long JSON fraction and exponent, nulls, Unicode and 256 binary bytes.

### Repeated catalog reads under load

One Waitress process with four threads served three scoped listings on loopback. Sixteen persistent clients checked every response against that scope's complete expected data. The generator used a bounded queue and counted arrivals dropped before transmission. A small per-worker cache holds up to 64 successful, scope-specific responses of at most 32 KiB each. Authentication and field validation still run on each request.

At the 2,000 requests/s stage of four five-second-per-stage runs, the uncached implementation delivered 949 and 911 valid responses/s. With the same SQLite file, the cached implementation delivered 1,997 and 1,996 valid responses/s. The two cached runs dropped 14 and 19 arrivals before sending them. All transmitted responses passed validation in each run. These measurements cover repeated reads of the illustrated three catalog listings.

| One-minute sustained run | Observed |
|---|---:|
| Offered / sent / validated responses | 120,000 / 119,926 / 119,926 |
| Dropped by the generator / response errors | 74 / 0 |
| Valid responses per second, including drain | 1,998.76 |
| Scheduled arrival to completion P50 / P95 / P99 | 0.538 / 5.800 / 15.117 ms |
| Send to completion P50 / P95 / P99 | 0.411 / 4.619 / 9.282 ms |
| Server CPU time / peak sampled resident memory | 43.61 s / 27,557,888 bytes |

The PostgreSQL-backed Go suite passed 285 tests and subtests, with the race detector green in eight packages. All 28 standalone target unit tests passed. The existing standalone pricing, signed function update and six-account bookstore fixtures also passed. The local preview kept its original database container and sample store data and served the catalog guide over both HTTP and MCP.

[Machine-readable results](standalone-catalog.json) · [Reproduce](../tests/README.md#standalone-flask-catalog-and-scoped-snapshots) · [Catalog operator guide](../docs/standalone-catalog.md)

## Standalone PHP and Laravel book catalogs

A frozen project's scoped catalog can now be exported to plain PHP or a Laravel 13 application. Laravel registers a real HTTP controller and ships its Composer lock and Artisan entry point. The generated service reads its local SQLite file. The source exporter acquires each caller's view through the existing authenticated API. The PHP targets export one resource and up to eight scoped read grants. Order and payment workflows are outside this export.

A seven-book source was exercised through 330 HTTP checks across the source, Flask, plain PHP and Laravel. Each detached PHP target was also checked after restart. The source API processes had stopped and the test PostgreSQL container had been removed. Each seller saw three books including its own draft. The public-facing grant saw four published titles and their prices. Withdrawing a source seller role prevented re-export with that session. The generated services rejected writes with HTTP 405. Both protected the database and private manifest from direct HTTP access.

A separate wire test preserved a 45-digit JSON integer, fractional and scientific notation, signed 64-bit limits, an exact decimal string, Unicode, binary and null values through all three targets. The SDKs received the same 1,172-byte scoped snapshot. A second disposable project used the resource name `research_notes`. Both SDKs received all 1,181 bytes and each generated target served the same typed data on its own research-notes route after source shutdown. The PHP recovery test atomically rotated a key on a running server, observed HTTP 403 for the old key and recovered exact rows after restoring the original database. A structurally valid SQLite file with the wrong digest returned HTTP 503 on data reads. The lightweight health probe stayed available during that specific integrity mismatch.

The plain PHP package also passed its integrity recovery drill and 43 catalog requests on PHP 8.2.36 with SQLite 3.46.1. The framework was tested on PHP 8.4.27 and SQLite 3.46.1. Composer 2.11.3 installed the 75 locked runtime packages from a private populated cache with its network disabled. A separate official advisory check returned zero advisories for the lock on December 1, 2026. The test exposed a Laravel default which tried to clear an unrelated database-backed cache. The generated file cache configuration allowed both `php artisan optimize` and `php artisan optimize:clear` to complete, with scoped reads verified in both configurations.

| PHP-FPM recovery through Nginx | Plain PHP | Laravel |
|---|---:|---:|
| Time to observe replacement of an interrupted worker | 20.493 ms | 22.913 ms |
| Master restart through verification of all three scopes | 50.246 ms | 328.909 ms |
| Superseded seller key / protected files | 403 / 404 | 403 / 404 |

The gateway used one Nginx worker and two PHP-FPM workers per target. The test confirmed from the private access log that each worker served scoped responses. During the separate full upstream interruption, Nginx returned HTTP 502. Both catalogs recovered on the original Nginx listener.

The PostgreSQL-backed suite passed 285 Go tests and subtests. The race detector passed in eight packages, and all 31 standalone target unit tests passed. The six-account marketplace, signed bookstore price update, and detached Flask pricing fixtures passed. The existing loopback preview retained its database container, store schema and sample product. Its HTTP and MCP catalog guides returned the same PHP and Laravel export instructions.

### Scoped reads on two PHP-FPM workers

On one local host the generator offered 100, 500, 1,000 and 2,000 requests per second for five seconds per stage. Sixteen HTTP clients rotated through three authenticated views of the seven-book fixture. Each response was checked against the exact bytes and headers for its scope. Across five configurations the generator offered 90,000 arrivals and sent 56,999 requests. Every transmitted response passed validation. The generator dropped 33,001 arrivals before sending them.

| Configuration at 2,000 offered/s | Valid responses/s including drain | P95 from scheduled arrival (ms) | Dropped of 10,000 arrivals |
|---|---:|---:|---:|
| Plain PHP, OPcache off | 1,994.33 | 15.622 | 27 |
| Plain PHP, OPcache on | 1,999.86 | 2.482 | 0 |
| Laravel, OPcache off | 38.00 | 1,343.198 | 9,763 |
| Laravel, OPcache on | 596.26 | 92.115 | 6,974 |
| Laravel, OPcache on and Artisan caches built | 793.33 | 76.505 | 5,991 |

Both OPcache-enabled Laravel configurations handled all 2,500 arrivals during the 500/s stage. Running `php artisan optimize` on the release reduced P95 at that stage from 15.374 to 7.515 ms in this run. The workload used a small fixed catalog, a local Unix FastCGI socket, two PHP-FPM workers, one Nginx worker and JIT disabled. The results file includes P50/P95/P99, CPU, sampled RSS, and dropped arrivals by cause for each stage. Summed RSS includes shared pages in each process.

[Measurements](standalone-php.json) · [Run the tests](../tests/README.md#standalone-php-and-laravel-catalogs) · [Export a catalog](../docs/standalone-catalog.md)

## Standalone Laravel inventory reservations

A frozen native workflow can become a writable Laravel 13 application with independent credentials and a private SQLite database. The compiler accepts a two-resource definition with a stock decrement, a linked reservation insert and fixed seller read policies. It takes the input, operation, field and step names from the source. Captured data supplies the opening inventory. An operator assigns each local calling principal to one scope.

On the native bookstore, two buyers competed for the final book. One received HTTP 200 and one received HTTP 409. After stopping NexusCore and removing the disposable PostgreSQL container, two PHP-FPM workers produced the same outcome. Six simultaneous retries with identical inputs returned the same reservation UUID. After a committed response was lost on the downstream connection, the restarted service returned the original UUID. Five distinct purchases produced five linked receipts. The independent ledger and both sellers' final balances were checked directly.

A separate event ticket project used a different operation, resource, stock column, argument names and step names. The native and generated operations each reserved 2,147,483,649 units, leaving two. The other venue kept its five units. A repeated key returned the existing ticket. An attempt outside the caller's venue returned HTTP 409.

### Failures and recovery

- When an early implementation waited for SQLite's writer lock, an already admitted request could commit after its bearer was revoked. On the same controlled workload the corrected service checked the grant again after acquiring the lock and returned HTTP 403. Another queued request lost access to its prior receipt after the operator reassigned its scope. A hard cutover across the separate grant file and SQLite still requires draining active transactions.
- A private test held the writer lock beyond the configured timeout, then introduced a controlled database failure at receipt insertion. Both calls returned HTTP 503. The same stock balance, zero reservations and zero receipts remained after each failure. Sixteen concurrent retries with the original key then produced one debit, one reservation and one receipt.
- Two restarted PHP-FPM workers served 2,048 repeated requests from eight clients, each validating the original receipt. An online SQLite backup taken after acknowledgment returned that same receipt on a fresh gateway while the original database was offline. A snapshot taken before the sale still contained the opening balance.
- Twelve concurrent initializer processes produced one new 0600 database. The drill modeled process loss after the verified seed had been linked at its final name. Rerunning the initializer finished that interrupted publication with the same inode and content. It refused a different dataset, an active publisher, an unrelated hard link and a database that already held a reservation.

The generated README was executed in a clean directory. The documented grant, sample item lookup and purchase commands returned the same receipt twice. The native suite passed 285 Go tests and subtests against disposable PostgreSQL, with race checks in eight packages. The standalone unit suite passed 42 tests. The six-account marketplace, signed pricing and independent Flask function fixtures also passed. The existing loopback preview retained its database and sample product. HTTP and read-only MCP returned the same inventory export guide.

### New purchases under load

The first two-worker run exposed an intermittent HTTP 503 while another writer removed SQLite's rollback journal. Of 6,835 requests sent, 6,827 produced matching sales and receipts. A separate instrumented run recorded a regular 0600 journal with a link count of zero on all six occurrences of the filesystem check failure. That inode was already unlinked. The revised check accepts this transient observation while refusing a multiply linked journal. A separate fixture preserved the unrelated hard link, returned HTTP 503 and recovered after the test link was removed.

Three five-second-per-stage campaigns offered 100, 500, 1,000 and 2,000 **new purchases per second**, alternating between two sellers. Every sent purchase had a new idempotency key and a quantity of one or two units. Across the three campaigns the generator scheduled 54,000 arrivals, dropped 32,945 before transmission and sent 21,055. Each transmitted request produced one validated response, one reservation and one matching receipt. Both sellers' final stock reconciled to the quantity actually sold. Replaying a committed key after restarting the gateway preserved the receipt in each campaign.

| SQLite journal at 2,000 offered/s | Valid purchases/s including drain | P95 from scheduled arrival (ms) | Dropped of 10,000 arrivals |
|---|---:|---:|---:|
| DELETE, first run | 423.66 | 148.793 | 7,822 |
| WAL | 418.15 | 139.876 | 7,858 |
| DELETE, repeat | 449.96 | 138.245 | 7,710 |

The generated application ran with two PHP-FPM workers, OPcache and Laravel's optimized configuration on one local host. Both journal configurations used full synchronous writes. These measurements cover durable stock purchases in the illustrated workload. The evidence includes P50/P95/P99, CPU, peak sampled RSS, all generator drops and independent SQL reconciliation.

[Machine-readable measurements](standalone-inventory.json) · [Reproduce the runs](../tests/README.md#writable-laravel-inventory-reservations) · [Export and operate the service](../docs/standalone-inventory.md)

## Source inventory handoff

A project editor can pause changes to a frozen project's records and definition while scoped reads remain available. PostgreSQL drains admitted transactions and installs the guards in one commit. Each activation has a generation and a random ID. The Laravel exporter verifies both inside every seller's snapshot transaction and checks the hold again before publication.

In the final two-replica bookstore run, six clients sent 120 new reservations. The source accepted 12 and returned `409 project_write_fenced` to 108. A separate committed reservation lost its response. After both API processes were killed, repeating it with the original key recovered its receipt. The source ledger held exactly 13 reservations. The fence acknowledgement took 34.763 ms in this run. All 40 seller reads and 48 health checks succeeded during the traffic window.

| Seller | Initial native units | Native debits | Final native units | Laravel opening units | Laravel after purchase and retry |
|---|---:|---:|---:|---:|---:|
| East | 400 | 13 | 387 | 387 | 385 |
| West | 500 | 10 | 490 | 490 | 490 |

The drill killed the exporter while it received the second scoped snapshot. The destination directory had not been published. After confirming the active acquisition, a fresh process completed the export. Then the test removed the source database and served a purchase through Laravel 13.44.1 and PHP-FPM. Retrying that purchase left one reservation and one receipt. A separate capture that changed acquisitions between sellers returned HTTP 409 on its second read and produced no bundle.

### Recovery and authority

A process killed during trigger installation left generation zero and zero guards. A transaction admitted on the previous native release completed before a later fence acknowledgement. The held database refused fresh writes and rolled back a signed definition change from both the previous and current binaries. The previous API reported a generic HTTP 500. The current API returned HTTP 409 with `project_write_fenced`. A PostgreSQL process kill and an API restart preserved the confirmed balance and the acquisition. The exact signed change succeeded after the editor released the hold.

Logical recovery found a second boundary. Restoring an earlier backup and acquiring the hold independently on two branches produced the same project, generation and definition, with 15 units on one branch and 20 on the other. The random activation IDs differed. The recovered branch rejected both a scoped read and a release addressed to the original acquisition. The shipped restore script also rejected its backup when supplied the other branch’s handoff receipt. A matching restore preserved its guard, 15 units and the original purchase receipt. Taking a subsequent logical backup of a recovered cluster supports an explicit current PostgreSQL operator via `NEXUS_BACKUP_USER`.

Three trusted backups and four attempts verified the restore gate. A damaged fixture retained its stock row and all three guard triggers under the wrong resource table name. Supplying the correct project receipt still stopped recovery. The matching restore completed in 6.129 seconds in this drill. Passing native regressions included 305 Go tests and subtests against PostgreSQL, race checks in eight packages, 53 standalone exporter tests and the six-account marketplace scenario.

### Read traffic while sales are paused

Six five-second stages alternated the order of fenced and unfenced runs. Each successful read verified three authorized rows, their exact fields and balances on one of two replicas. The generator scheduled 32,500 arrivals, dropped 608 before dispatch and validated all 31,892 transmitted responses. Latencies below start at the scheduled arrival. Throughput includes drain time.

| Offered reads/s | State | Valid reads/s | P50 / P95 / P99 (ms) | Dropped before dispatch |
|---:|---|---:|---:|---:|
| 250 | Open | 250.00 | 1.846 / 4.806 / 8.766 | 0 |
| 250 | Fenced | 250.00 | 1.864 / 5.024 / 8.323 | 0 |
| 1,000 | Fenced | 996.49 | 2.964 / 11.551 / 43.660 | 12 |
| 1,000 | Open | 994.47 | 2.683 / 10.522 / 42.741 | 27 |
| 2,000 | Open | 1,946.46 | 6.849 / 26.275 / 44.989 | 259 |
| 2,000 | Fenced | 1,936.24 | 6.630 / 28.726 / 44.233 | 310 |

These rates describe short local reads. The machine report includes sampled API CPU, RSS and database connections. After the load, a new purchase was refused and a restart recovered the balance and original receipt. Deployment cutover still requires one authoritative destination ledger and independent reconciliation of payments and uncertain source orders. [Machine results](inventory-handoff.json) · [Reproduce locally](../tests/README.md#source-inventory-handoff-and-recovery) · [Operator guide](../docs/standalone-inventory.md)

## Upgrade a live Laravel ledger

A project editor froze a two-seller reservation workflow. While a single native acquisition remained active, the export tool from `ce124b2` produced release A and the current exporter produced releases B and C. Each had a different dataset ID. The fixture shut down NexusCore and removed its PostgreSQL container before sending purchases to the independent Laravel 13 gateways.

The two upgrades kept the same SQLite file and took 55.5 ms and 56.4 ms on this small ledger, including the pre-upgrade backup. All three predecessor receipts remained readable under their original principal, including a purchase with a lost reply and a subsequently rotated credential. The final ledger held five purchases with 34 units in the east shop and 58 in the west. A fresh copy of the first rollback snapshot returned the three original receipts through the predecessor. The two later purchases stayed on the final ledger. The check also exported a real pair of swapped seller authorizations. Migration refused it before creating a backup or changing stock.

| Additional exercise | Result |
|---|---|
| A legacy purchase owns the SQLite writer when migration starts | The sale committed before snapshot. After its HTTP reply was dropped, the target returned the same receipt and the backup contained one debit. |
| A queued predecessor request waits behind migration | Fresh and replay requests from each retired layout returned 503. The active release returned the original receipt. Two concurrent proposed successors produced one successful transition. |
| Process interruption in SQLite DELETE and WAL modes | Interrupted before snapshot publication and before commit. An interrupted command reused a current snapshot and refused one predating another sale. After commit without operator acknowledgement, a retry verified the sealed backup and returned `already_applied`. |
| File growth capped after snapshot publication | A 32,768-byte snapshot survived the failed commit. Old Laravel replayed its purchase. With the child limit removed, repeating the command produced a 45,056-byte target ledger and the new service replayed it. |
| Signed metadata revision on an operator-drained source | A native signed update added an optional field. The manual migration required `--allow-manual-source` on both plan and apply, preserved both earlier receipts and accepted a third sale at definition version 2. A subsequently signed change to the quantity input name and a downgrade were both refused. |
| Offline history scan | With 100,000 SQL-preloaded purchases, 1,000 items and 64 principals, plan took 0.631 s and apply including backup took 1.431 s. Peak process RSS during apply was 21,536,768 bytes. All stock, reservation and receipt columns agreed in the live target, the original snapshot and the independent expected digest. |

### Purchases over HTTP during the upgrade exercise

Each journal mode used a fresh native project with 20,000 units in each of two shops. Two PHP-FPM workers served new purchases through Nginx. For each release a bounded open-loop generator offered 100, 500, 1,000 and 2,000 requests/s for three seconds each. The table shows the 2,000/s stage, comprising 6,000 scheduled arrivals per row. End-to-end P95 starts at the scheduled arrival. Process startup, drains, reconciliation and migration ran outside these load stages.

| SQLite journal | Release | Completed orders/s | Valid orders | Arrivals never dispatched | HTTP or content errors | P95 |
|---|---|---:|---:|---:|---:|---:|
| DELETE | Predecessor | 428.18 | 1,324 | 4,676 | 0 | 186.6 ms |
| DELETE | Successor | 408.80 | 1,273 | 4,727 | 0 | 163.5 ms |
| WAL | Predecessor | 362.86 | 1,141 | 4,859 | 0 | 159.2 ms |
| WAL | Successor | 344.65 | 1,076 | 4,924 | 0 | 165.5 ms |

All 15,707 acknowledged HTTP purchases reconciled to their buyer receipts and stock across both exercises. Both rollbacks matched every predecessor purchase, the target replayed an original receipt after FPM restart and a second operator invocation preserved subsequent sales. Applying the upgrade took 89.7 ms with 4,319 prior receipts in DELETE mode and 120.4 ms with 3,886 in WAL mode. These short local runs include saturation and dropped arrivals. The JSON evidence includes every offered rate, dispatch counts, P50/P95/P99, CPU, sampled RSS and operator command timings.

The PostgreSQL-backed suite passed 305 Go tests and subtests. Eight packages passed the race detector. Go vet, module verification, 72 standalone Python tests, 12 test harness tests, three MCP tests, six TypeScript tests and the independent marketplace's six-account purchase scenario passed. The replacement local preview returned identical migration instructions via HTTP and read-only MCP and retained the original store and product. Runtime validation used Linux amd64. Shipping a complete multi-framework marketplace, carrying live payments and migrating stock ownership are outside this export profile.

[Machine-readable measurements](inventory-ledger-migration.json) · [Operator procedure](../docs/standalone-inventory.md#upgrade-a-live-laravel-ledger) · [Reproduction commands](../tests/README.md#upgrading-a-live-laravel-ledger)

## Guarded signed updates for generated Laravel services

The frozen native source stayed fenced throughout two signed definition changes. Each manifest named the previous generation and acquisition ID and added a private, optional field on the stock resource. The exporter captured each direct successor from its native continuity receipt. The source and its PostgreSQL database were removed before the generated Laravel applications migrated the same live SQLite file. Four acknowledged purchases retained their reservation IDs and seller balances after both upgrades. Native stock stayed at 42 and 65 while final destination stock was 37 and 58.

The native API refused four new purchases during rollout. A lost release acknowledgement followed by process termination recovered the original deployment receipt on the replacement API. The drill also checked an unrelated acquisition, a skipped successor, an unauthorized signer and changes to the seller ownership rule, a role and a publicly visible field. The store and server tests include an aborted schema transaction before commit and normal application requests after rollback. The guarded transaction uses the project migrator's application schema search path for DDL.

Native request replay is tied to schema version. Resolve uncertain native purchases before advancing the definition, or look up the original authorized reservation afterwards. The detached Laravel receipt history supports replay across the verified migrations. End-user accounts, external payment lifecycles and administration screens remain separate work for a whole-project compiler.

[Guarded HTTP and restore evidence](guarded-ledger-update.json) · [Run the example](../docs/standalone-inventory.md) · [Arabic guide](../docs/install-ar.md)

## Full-definition Laravel CRUD export

A frozen publisher definition generated a standalone Laravel 13.44.1 application with two native SQLite tables, seven fields and four grants across two seller roles. Its committed example starts with an empty database. The public source API and the generated HTTP API agreed on 28 cases, including edits, deletion, signed 64-bit integers, row boundaries and private fields. The target ran with the source process and PostgreSQL removed. The download contains the same 14 files used in the comparison. The packaged README was run from an extracted copy with offline Composer, two newly issued server credentials and SQLite integrity verification.

A larger frozen ebook marketplace passed its six-account purchase exercise on NexusCore. Its Laravel preflight returned 50 blocking declarations across seven resources, including all 11 workflows. Plan and export returned the same report and created no partial application. Four simultaneous publishers exporting the supported definition to one new directory produced one complete release. In two independent installations with identical definitions, binding the wrong project's database failed the health check. Changing a grant while a write waited for a SQLite lock denied the pending write, both on credential rotation and on role reassignment.

Two local runs used PHP 8.4.27, SQLite 3.46.1, one Nginx worker and two PHP-FPM workers. Each stage offered concurrent scoped creates and reads for three seconds. Throughput includes the drain time for dispatched requests.

| Offered requests/s | Valid responses/s, run 1 / run 2 | Arrivals dropped before dispatch, run 1 / run 2 | P95 from dispatch, ms, run 1 / run 2 |
|---:|---:|---:|---:|
| 100 | 100 / 100 | 0 / 0 | 214.0 / 8.7 |
| 500 | 425.9 / 497.3 | 176 / 5 | 52.6 / 31.4 |
| 1,000 | 361.0 / 512.1 | 1,885 / 1,416 | 59.6 / 39.2 |

All 6,118 dispatched requests across the two runs returned the expected content. Both installations reconciled every acknowledged insert by seller after an FPM restart. Results include client saturation and variation on a shared host. The JSON includes P50/P95/P99, CPU, RSS, dispatch counts and database totals per run.

The database-backed Go suite passed 323 tests and subtests. Eight packages passed the race detector. Go vet, module verification, 95 standalone Python tests, 13 harness tests, four MCP tests and seven TypeScript tests passed. The prior Laravel reservation exporter passed its independent HTTP exercise. The updated loopback preview retained the same database, schema and product and served matching project-export instructions over HTTP and read-only MCP.

[Measurements and package fingerprints](laravel-project-export.json) · [Operator guide](../docs/standalone-project.md) · [Test commands](../tests/README.md#full-definition-laravel-crud-export)

## Cold-chain dispatch

The native binary from checkpoint 281f0a8 served two independent API processes on a disposable PostgreSQL 17 cluster. A new frozen definition modeled nine resources. One operation credential could dispatch a whole order and could not edit balances directly. A successful response represented eight writes, or nine for an order that required an inspection request. The stored order bound the account, inventory lot, transport lane and inspection requirement. Each dispatch consumed one inventory unit, one refrigerated slot and 7,500 cents in internal credit.

All thirteen functional refusals left the nine business tables unchanged. Among 32 competing orders, seven obtained slots and 25 stayed ready. Another 16 simultaneous calls with the same credential, key and payload produced one charge and the same receipt. Two unrelated orders with separate inventories, lanes and balances also competed for one unique seal at the final write. Both replicas independently verified the losing order and its balances before it retried successfully with a replacement seal.

The interruption fixture observed write locks on the first eight business tables while the ninth insert waited on the seals table. It terminated that one PostgreSQL session. HTTP returned 500 with code `database_error`, and all nine tables matched their pre-dispatch state. Retrying booked the shipment once. In a separate attempt, the commit completed and the downstream HTTP response was lost. A replacement API process replayed the same nine identifiers. The account showed one charge. A changed request using the committed key returned HTTP 409.

The closed-loop campaign shared one lot, lane and account per stage and alternated calls across the two APIs. Half of the orders required inspection. Timings cover full dispatch requests and include time waiting for a client slot. Setup and independent reconciliation are outside the timed interval.

| Concurrent clients | Dispatches | Seconds | Dispatches/s | P50 ms | P95 ms | P99 ms |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 32 | 0.159 | 201.77 | 4.57 | 8.70 | 9.08 |
| 8 | 96 | 0.464 | 206.91 | 29.93 | 81.18 | 107.53 |
| 24 | 192 | 0.773 | 248.26 | 38.79 | 234.62 | 555.29 |
| 16 | 4,096 | 16.062 | 255.01 | 39.81 | 185.23 | 298.14 |

Both APIs returned the expected result for all 4,416 dispatches. Reading every row back after each stage verified 37,536 workflow steps and 33,120,000 cents of debits. At the end, the fixture killed and restarted the PostgreSQL container. All 24,467 business rows across the nine tables matched their pre-crash contents, and the original nine-step receipt replayed without an extra booking. These are local short-run measurements. Inventory clearance and inspection requests are application records. External payments, physical inspections and carrier callbacks were outside the exercise.

The PostgreSQL-backed Go suite passed 324 tests and subtests, the race detector passed eight packages, and Go vet passed.

[Machine-readable results](coldchain.json) · [Arabic guide, request and reproduction command](../examples/coldchain/README.md) · [Workflow definition](../examples/coldchain/spec.json)

## Foreign keys in independent Laravel projects

A frozen books project generated two indexed SQLite foreign keys. Every book requires a publisher and may have a distributor. An editor can export a definition with forward, cyclic or self references to declared resources. Direct record writes accept a hyphenated UUID in either case and store its canonical lowercase form. Both source and destination return HTTP 409 for a missing parent or a parent still in use. A separate record grant controls access to the parent's fields. A role allowed to set a reference can link a known parent ID even when it cannot read the parent. Applications requiring a shared owner need an ownership rule beyond a foreign key.

The local exercise compared 51 HTTP results with the native PostgreSQL service, including 13 requests issued after restarting the detached Laravel gateway. A separate fixture created both a self-reference and a two-table cycle. Both services refused the two blocked deletes and allowed deletion after the cross-table edge was released. A restricted role could change the permitted child reference and received HTTP 403 when it tried to read the parent.

Two independent PHP processes raced deletion of a publisher against 24 creates and 24 edits. For creates, parent deletion won 16 races and book creation won eight. For edits, deletion won 14 and the optional distributor assignment won ten. Each losing operation returned HTTP 409. A SQLite online backup was restored to a separate file with fresh grants. Both foreign key constraints were present, all 19 publishers and 33 books matched, SQLite reported zero foreign key violations, and all three previous credentials were refused. A publisher created after the backup was absent at the recovery point.

The larger ebook marketplace definition now has ten recognized references and 30 remaining blockers including eleven workflows. Its preflight and export both refused to generate a partial backend. The previous scalar publisher exercise still matched on all 28 cases. The PostgreSQL-backed Go suite passed 324 tests and subtests, eight packages passed the race detector, Go vet and module verification passed. The standalone Python suite passed 101 tests, the harness passed 13, MCP passed four, and TypeScript passed seven. The updated private preview retained its store schema and product and served the same instructions over HTTP and read-only MCP.

[Verification data](laravel-project-relations.json) · [Operational scope](../docs/standalone-project.md) · [Reproduction commands](../tests/README.md#parent-and-child-records-in-an-exported-laravel-project)

## Scoped relationship reads in generated Laravel projects

A frozen project can generate `POST /v1/projects/{id}/query` in Laravel. The operator selects public fields from the base resource and up to three outgoing foreign keys. Each included resource applies its own GET grant, visible fields and row predicate. If the role lacks GET on a selected parent resource, the request returns 403. If a row predicate hides a publisher, the book can still appear with a null publisher. A visible publisher whose requested field is null remains an object with that field.

The publisher exercise made 34 query calls on each backend, comparing projected data and error codes, then checked five calls after a Laravel process restart. The original PostgreSQL source was removed before the detached exercise. A separate five-book recovery fixture traversed pages of two, two and one book. After a restart it read the publisher's updated name. With the same credential and an unexpired cursor on a restored backup it read the previous name. A different role, reassigned bearer, replacement credential and fresh installation all failed to reuse that cursor.

The size fixture linked 71 books to one publisher through two references per book. The publisher's name occupied 60,000 bytes. Both services rejected a 70-book projection with HTTP 413 and returned no partial page. The generated service returned 69 books in 8,288,611 response bytes, followed by the last two books. Selecting only publisher IDs returned all 71 in 13,572 bytes. Peak resident memory for that PHP process reached 61,763,584 bytes over the exercise. The generated service budgets the encoded items, including wrappers. The native service accounts for the projected components, so their precise rejection thresholds may differ.

The previous 28 scalar CRUD cases and 51 direct foreign-key cases passed. The native PostgreSQL suite passed 324 tests and subtests, eight packages passed race checks, and the standalone Python suite passed 105 tests. The private preview retained its store data and served matching retrieval instructions through HTTP and MCP. Text range comparisons, full-text search, multi-hop reads and migration of populated CRUD installations remain outside this export profile.

[Machine-readable verification](laravel-joined-reads.json) · [Example definition](../sdk/standalone/examples/publisher-joins.json) · [Reproduction commands](../tests/README.md#scoped-relationship-reads-in-generated-laravel-projects)

## Retrying a native multi-resource batch

In source revision `273cd88`, the native batch route accepted an `Idempotency-Key` without using it. An HTTP client submitted one six-entry book sale, observed its commit independently, closed the connection without reading the response, and retried the same request. All twelve postings were visible. Clients on that release have to reconcile ambiguous writes before retrying during an upgrade.

The corrected native route stores the ordered response in the same PostgreSQL transaction as the writes, audit event and change publication. A retry with the same project credential, operations and schema version returns the original result. A conflicting mutation returns HTTP 409. A failed transaction leaves the key reusable. When a fence pauses new writes, the client can still retrieve a previously committed receipt. All participating API replicas must run the correction. Read-only batches continue to read current state. Batch access remains limited to built-in service credentials.

The six-step sale created an order, recorded stock movement, charged an internal buyer ledger, credited the seller, booked the marketplace fee and granted a download right. A missing book on the final step rolled back all six entries. The corrected request then succeeded with the same key. The original six results survived a lost reply, write fencing and a forced restart of both the API and PostgreSQL. While fenced, a new sale was refused. A second authorized writer made a separate sale after the fence was released. No payment provider participated.

Two replicas processed five-table purchases with three attempts per purchase. Each stage used a fresh project. In the matched 24-purchase exercise, all three concurrency levels produced 72 orders per stage before the fix and 24 after it. The larger fixed-binary exercise completed all 4,608 HTTP requests. Reading every table back confirmed exactly 1,536 purchases and 7,680 entries across the three projects. Every returned record ID matched a persisted entry.

| Concurrent clients | Requests | Requests/s including retries | HTTP P50 / P95 / P99 (ms) |
|---:|---:|---:|---:|
| 1 | 1,536 | 288.65 | 2.463 / 5.430 / 11.753 |
| 8 | 1,536 | 835.32 | 8.920 / 13.832 / 19.194 |
| 24 | 1,536 | 1,149.74 | 18.372 / 33.675 / 60.950 |

The fastest stage lasted 1.336 seconds. The client, APIs and database shared the machine. Five additional race-detector runs exercised competing requests and credential revocation. Two requests blocked on receipt locks were denied after the editor revoked their writer. A 17-operation batch replayed an exact 8 MiB compact result, including the maximum signed 64-bit integer. Increasing the result by one byte returned HTTP 413 and left zero new records. Python and TypeScript also replayed the same five-book receipt across SDKs.

The local preview retained its database, existing product and schema. HTTP and read-only MCP served the same batch instructions. The general Laravel export still requires a separately implemented and verified policy-aware batch endpoint.

[Machine-readable measurements](batch-retries.json) · [Reproduction commands](../tests/README.md#native-multi-resource-write-retries) · [Operator and SDK guidance](../docs/workflows.md#atomic-batches-of-record-operations)
