# Durable jobs and outgoing webhooks

The project job queue persists task payloads, delays, leases and acknowledgments in PostgreSQL. Independent worker processes claim work over the same private project API. A database restart preserves pending work. A worker crash makes an unfinished delivery eligible for another claim when its 60-second lease expires.

## Enqueue and process a task

Each route below starts with `/v1/projects/{id}`. Use a project Bearer credential. Editor and writer credentials can enqueue ordinary work. Only editors can enqueue the reserved `webhook` channel. Reader, writer and editor credentials can inspect status. A worker key with the role `queue:billing` can claim or settle only jobs in the `billing` channel. Issue it through the editor's `POST /keys` route.

| Method and path | Input | Result |
|---|---|---|
| `POST /jobs` | `{"channel":"billing","payload":{"invoice_id":"i7"},"delay_seconds":5}` and header `Idempotency-Key: invoice-i7` | ID, state and time when the job becomes eligible |
| `GET /jobs/{job}` | No body | Channel, state, attempts and eligible time |
| `POST /jobs/claim` | `{"channel":"billing"}` | `{"job":null}` or a job with payload, secret lease token and lease expiry |
| `POST /jobs/{job}/ack` | `{"channel":"billing","lease":"<from claim>"}` | Completed status |
| `POST /jobs/{job}/fail` | Same input as ack | Queued status with backoff, or failed status after five attempts |

Use one idempotency key per logical task. An unchanged retry by the same project credential returns the existing job. A changed payload, channel or initial delay returns 409. Identifiers use lowercase ASCII names for channels, with digits and underscores allowed after the first letter. A project can retain up to 1,024 jobs, each with a JSON object payload of up to 32 KiB. Enqueue accepts delays up to seven days. Completed and failed jobs become eligible for cleanup 24 hours after completion, and cleanup runs during enqueue. Store business receipts in the application's own durable records when they must outlive that window.

A worker claims a job just before processing it. An explicit failure schedules retry after 2, 4, 8 or 16 seconds. An expired fifth lease becomes terminal on the next claim for its channel. The API checks the worker credential, channel, lease token and expiry on settlement. Repeating a successful ack with its original token returns the committed state. A worker must make its external side effects idempotent by job ID, because it can crash after delivery and before ack.

## Run the signed webhook worker

Build `go build -o nexus-webhook ./cmd/nexus-webhook` and start `./nexus-webhook` in a trusted server process. Supply these environment variables through the operator's secret manager.

| Variable | Value |
|---|---|
| `NEXUS_URL` | NexusCore HTTPS origin or a local HTTP origin with a literal loopback IP |
| `NEXUS_PROJECT_ID` | The 24-character project ID |
| `NEXUS_QUEUE_KEY` | A key scoped to `queue:webhook` |
| `NEXUS_WEBHOOK_URL` | One exact HTTPS receiver URL chosen by the operator |
| `NEXUS_WEBHOOK_SECRET` | Base64 encoding of 32–128 independently generated random bytes shared with this receiver |
| `NEXUS_WEBHOOK_LOCAL_TEST` | Set to `true` only during a loopback test to allow an explicitly configured literal loopback receiver |

Enqueue `{"channel":"webhook","payload":{"event":"order.paid","order_id":"o7"}}` as a project editor with an idempotency key. The worker sends the payload to its configured receiver and signs its exact transmitted bytes. Jobs cannot choose a destination or HTTP headers. The worker refuses redirects and checks DNS results before dialing. The core authorization header and secret key stay on the worker.

Run one destination configuration per project webhook channel. Replicas consuming the same channel must use the same destination and signing secret. Success requires an HTTP 2xx response within the worker's eight-second request timeout. The receiver should use a transaction to deduplicate by delivery ID and record its side effect together, then respond with 2xx.

## Verify the webhook at the receiver

Read the raw HTTP request body before parsing JSON. Read the `Nexus-Timestamp`, `Nexus-Delivery-ID` and `Nexus-Signature` headers. Reject invalid headers and timestamps outside a short tolerance such as five minutes. Expect 32 lowercase hexadecimal characters for the delivery ID and a decimal Unix timestamp. Build the byte sequence

```text
ASCII(timestamp) + "." + ASCII(delivery_id) + "." + raw_request_body
```

Compute HMAC-SHA-256 with the decoded shared secret. Compare `v1=` followed by the lowercase hexadecimal result to the signature header with a constant-time comparison. Only after successful verification should the receiver attempt its durable delivery-ID deduplication and parse the business payload. The sample receiver in `tests/jobs.py` demonstrates verification on loopback.

## Reproduce acceptance

Run `go test ./cmd/nexus-webhook`, build the worker, start a disposable local NexusCore instance, export `NEXUS_URL` and `NEXUS_ADMIN_TOKEN`, and execute `python3 tests/jobs.py`. If the worker binary is elsewhere, set `NEXUS_WEBHOOK_BIN` to its path. The acceptance script uses two test projects, races independent claimers, exercises retry and channel authorization, and verifies an actual HTTP delivery to an ephemeral loopback receiver. Run `python3 tests/files.py` on the same disposable setup to verify private file roles, byte and count quotas, concurrent uploads and isolation.

To exercise a crash after a receiver commits its effect, run the [worker recovery test](../tests/README.md#webhook-worker-recovery-and-dispatch-delay). It launches the released worker twice against a disposable queue and checks the repeated delivery ID against a durable receiver ledger.
