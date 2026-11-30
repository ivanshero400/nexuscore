# In-app notifications and optional email

An editor can notify an existing project user by their user ID. Each browser authenticates with its own `nu_` session and can read or mark only its recipient's notifications. Treat titles and bodies as plain text when rendering them.

| Project-relative route | Credential | Request or result |
|---|---|---|
| `POST /notifications` | Editor | Supply an `Idempotency-Key` and `{"user_id":"<recipient UUID>","title":"Order ready","body":"Collect your order.","email":false}` |
| `GET /notifications?limit=20` | End-user session | Returns `items` newest first and optional `next_cursor`; pass that value as `cursor` for the next page |
| `POST /notifications/{notice}/read` | End-user session | Empty body. Returns the notice with its original `read_at` timestamp on repeat calls |

Prepend `/v1/projects/{id}` to each path. A send retry with the same editor key, idempotency key and content returns the original notice. Changing the content with that key returns 409. The title may contain up to 160 UTF-8 bytes, and the plain-text body up to 4,096 bytes. Each project retains at most 2,048 notices and each recipient at most 200. Inbox pages contain up to 50 entries. Notices expire after 30 days. Enqueue removes expired rows. A recipient cannot select another user ID or mark a foreign notice read.

Setting `email` to true adds a delivery job in the same PostgreSQL transaction as the in-app notice. The address comes from the recipient's project identity record. A missing email or a full queue causes the entire send to fail. The reserved `notification_email` channel accepts jobs from the notification service. App requests, schema triggers and generic schedules cannot use it for arbitrary addresses.

## SMTP notification worker

Build `go build -o nexus-notify ./cmd/nexus-notify`. The application image includes the binary at `/usr/local/bin/nexus-notify`. Start it as a separate process for each project that needs SMTP delivery.

| Variable | Purpose |
|---|---|
| `NEXUS_URL`, `NEXUS_PROJECT_ID` | Core HTTPS origin (or HTTP on a literal loopback IP) and the project's immutable ID |
| `NEXUS_QUEUE_KEY` | Project key issued with role `queue:notification_email` |
| `NEXUS_NOTIFY_SMTP_ADDR` | Trusted relay's host and implicit TLS port, e.g. `mail.example.org:465` |
| `NEXUS_NOTIFY_SMTP_FROM` | Operator-controlled plain sender address |
| `NEXUS_NOTIFY_SMTP_USER`, `NEXUS_NOTIFY_SMTP_PASSWORD` | Optional relay authentication, configured together |
| `NEXUS_NOTIFY_SMTP_CA_FILE` | Optional PEM CA bundle for a private relay, added to system trust roots |

The worker validates the relay certificate and requires TLS 1.2 or higher from connection start. It sends a single plain-text MIME message to the address in the trusted queue payload. Payload keys are `notice_id`, `to`, `title` and `body`. The worker validates mailboxes and encodes the subject and body. SMTP payloads and credentials stay out of worker logs. Use separate keys, environment and queues for notification email and outgoing webhooks.

The worker acknowledges the job after the relay accepts the message. Interruption between relay acceptance and queue acknowledgment can produce duplicate email under SMTP’s at-least-once submission semantics. Repeated deliveries use the same RFC message ID derived from the notification. A relay's acceptance does not establish inbox delivery.

## Verify locally

Start the API with a private `NEXUS_AUTH_DEV_MAILBOX` on a disposable instance, build the worker and export its path as `NEXUS_NOTIFY_BIN`. Run `python3 tests/notifications.py --mailbox "$NEXUS_AUTH_DEV_MAILBOX"` with the local admin credential. The test creates two real user sessions, checks read isolation and idempotency, races sends against the recipient quota, and sends one message to a temporary TLS SMTP server on loopback. It uses OpenSSL to generate a temporary certificate and requires no external mail service.
