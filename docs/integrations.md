# Payment integrations

NexusCore can create PayPal Orders and Stripe-hosted Checkout sessions from a trusted project backend. The backend calculates the payable total or selects an approved Stripe price from its own catalog. A buyer's browser receives the provider's approval or checkout link. Keep the project editor credential on the backend.

## Discover one integration

Start NexusCore, then request `GET /v1/integrations/paypal/instructions` or `GET /v1/integrations/stripe/instructions`. Each response identifies supported operations, input constraints, examples, expected fields, required settings and security rules. The catalog describes installed adapters independently of whether a merchant has configured credentials.

## Configure a project

Project-vault credentials take precedence for PayPal and Stripe keys and webhook credentials. A vault read failure stops the operation. Operators can also supply settings as environment variables on the **NexusCore process**. Its name is the prefix `NEXUS_PAY_`, the uppercase hex SHA-256 digest of the exact UTF-8 project ID, an underscore, then the suffix. Display just the prefix with this command after setting `PROJECT_ID` to the immutable project ID returned by NexusCore.

```sh
python3 -c 'import hashlib,os; print("NEXUS_PAY_"+hashlib.sha256(os.environ["PROJECT_ID"].encode()).hexdigest().upper()+"_")'
```

| Suffix | Purpose |
|---|---|
| `RETURN_URL` | Merchant-owned HTTPS destination after buyer approval or checkout |
| `CANCEL_URL` | Merchant-owned HTTPS destination after cancellation |
| `PAYPAL_CLIENT_ID` | PayPal REST app client ID for the selected environment |
| `PAYPAL_CLIENT_SECRET` | Matching PayPal REST app secret |
| `STRIPE_KEY` | Stripe secret or restricted key with Checkout Sessions and Refunds access |
| `STRIPE_WEBHOOK_SECRET` | Endpoint-specific Stripe signing secret |
| `PAYPAL_WEBHOOK_ID` | Registered PayPal webhook ID for this environment |
| `LIVE` | The exact value `true` selects live PayPal and requires a Stripe live key. Omit for PayPal sandbox and Stripe test mode. |

Provide values with the deployment's secret manager and restart the service after rotating process environment values. Use separate provider accounts or sandbox apps and credentials for independent merchants and deployments. For local sandbox checkout, callback URLs may use HTTP on localhost, 127.0.0.1 or ::1. Applications choose neither the provider API host nor the callback URLs.

## Execute an operation

Send the operation's input object as the JSON body to `POST /v1/projects/{id}/integrations/{provider}/{operation}`. Supply the project editor Bearer credential and an `Idempotency-Key` containing 1–128 letters, digits, underscores or hyphens. Send a stable key per logical write, persist it with the order, and use it with the same payload for retries. After the provider's idempotency retention window has elapsed, reconcile against the provider before issuing another write.

| Provider | Operation | Example body |
|---|---|---|
| PayPal | `create_order` | `{"currency":"USD","amount_minor":2450}` |
| PayPal | `get_order` | `{"order_id":"5O190127TN364715T"}` |
| PayPal | `capture_order` | `{"order_id":"5O190127TN364715T"}` |
| PayPal | `refund_capture` | `{"order_id":"5O190127TN364715T","capture_id":"3Y662965014333303"}` |
| PayPal | `get_refund` | `{"refund_id":"0K35355239430361V"}` |
| Stripe | `create_checkout` | `{"price_id":"price_Example","quantity":1}` |
| Stripe | `get_checkout` | `{"session_id":"cs_test_Example"}` |
| Stripe | `refund_checkout` | `{"session_id":"cs_test_Example"}` |
| Stripe | `get_refund` | `{"refund_id":"re_Example"}` |

PayPal accepts USD, EUR or GBP with an integer amount in cents or pence. Stripe accepts a preconfigured one-time price in the merchant's Stripe account and a quantity from 1 to 99. Supply a real operator-configured price ID for a sandbox trial.

1. Create the payment and persist its provider ID, local order ID, expected total, currency and buyer together. Send only the checkout or approval URL to that buyer.
2. On the return page, authenticate the buyer and retrieve the previously bound local order. Look up its provider ID from the server's stored mapping. PayPal orders require buyer approval followed by capture. For a repeated capture NexusCore retrieves the existing status first.
3. Reconcile on the server. For Stripe require `payment_status == "paid"` and matching `currency` and `amount_total`. With PayPal verify a completed capture, its currency and its exact amount in `captures`. PayPal amounts are decimal strings. Convert them with fixed-point arithmetic.
4. Commit fulfillment once in a transaction, keyed by the provider transaction or session ID. A user redirect, a checkout session in the open state or a PayPal order in the approved state is insufficient evidence of receipt.

The adapter tags provider objects with their originating project and checks this tag before lookup results or PayPal capture. The application's own order-to-buyer check is still required. Credentials, provider OAuth tokens, and unrestricted provider response bodies are excluded from results. Restrict checkout and approval links to the intended buyer and redact them from logs.

### Recover an interrupted request

On HTTP `502 outcome_unknown`, keep the payment pending. A timed-out request can have created an order or captured funds. If you know the provider order ID, use `get_order` to reconcile. For an unknown order ID, a retry within the provider’s retention window must use the same operation, payload, project and idempotency key. PayPal capture retries first retrieve the order. A completed order is returned without a second capture request.

During PayPal order creation the core compares the provider’s amount and currency with the submitted total. On `409 payment_mismatch`, stop checkout and reconcile the original merchant order before capturing or fulfilling it. The same rule applies when the merchant returns an earlier order for a reused key. Use a new key for each distinct logical write. The merchant’s retention policy limits deduplication.

## Full refunds

The two refund operations refund the remaining refundable balance to the original payment method. On Stripe, supply the existing paid Checkout Session. NexusCore retrieves it and obtains its PaymentIntent directly from Stripe. On PayPal supply the order and capture IDs. NexusCore verifies that the capture belongs to the project's provider order. Each refund carries a provider-side project marker that NexusCore checks again on lookup. Reconcile pending results with `get_refund`. Use transactional authorization in the merchant's own order system before requesting a refund.

Keep the Checkout Session ID and idempotency key with the refund request. If the call returns `502 outcome_unknown`, keep the refund pending. Within the provider’s retention window, retry with the original inputs and key. Match the returned `session_id` to the original order. The core checks that retrieved provider IDs match the IDs requested, and that a Stripe refund creation response refers to the original Checkout Session. A callback whose provider lookup returns a different object receives `502 provider_unavailable`. It can be redelivered after the provider returns the matching object. Complete local accounting only after reconciling the refund ID, amount, currency and status.

## Verified payment callbacks

The selected provider's instruction response includes its exact callback path, event subscription list and signing configuration. Register only those event subscriptions with your merchant provider. Register a separate callback for each project or environment. Use the project's endpoint-specific signing credentials. Keep the callback URL under the control of your HTTPS deployment.

Stripe verifies the original raw body using timestamped HMAC-SHA-256. PayPal submits the event and transmission headers to its official signature-verification API using the project's PayPal webhook ID and OAuth credential. The API accepts only expected PayPal certificate hosts and paths. Both handlers require a fresh transmission timestamp within five minutes and cap the body at 64 KiB.

NexusCore fetches the provider's current, project-tagged order, session or refund before recording the event. It atomically inserts a durable receipt keyed by provider and event ID and enqueues one job on `payment_events`. Project API callers cannot manually enqueue this reserved channel. Receipt and queue insertion roll back together if the queue is full. An authenticated redelivery returns a duplicate acknowledgment. Unsubscribed event types are ignored after verification.

Consume with a `queue:payment_events` project key as described in [the job queue guide](jobs.md). Payload keys are `provider`, `event_id`, `event_type`, `object_id` and `provider_state`. Match provider reference, amount, currency and status against your own stored order. Events can arrive out of order. Make your business transition idempotent per provider transaction and acknowledge the job after committing. No application order or balance changes automatically.

## Verification and coverage

Run `go test ./internal/integrations`. The contract tests use a local HTTP server to inspect methods, headers, encoded bodies, ownership checks, upstream errors and response filtering. A merchant-operated sandbox checkout additionally verifies provider acceptance and the buyer approval flow. This repository's contract tests use no merchant account and do not establish live provider certification.

The current adapters cover one-time checkout, PayPal capture, full-balance refunds, status lookup and signed provider callback reconciliation. Partial refund amounts, subscriptions, payouts, card storage and disputes need separate implementation. A disposable PostgreSQL integration test can be run with `NEXUS_TEST_DATABASE_URL=... go test ./internal/server -run TestPaymentReceiptAndQueue`. It routes Stripe requests to a loopback fixture and verifies a receipt, one queued event and trusted state after duplicate delivery.

[PayPal Orders API](https://developer.paypal.com/api/orders/v2) · [Stripe Checkout Sessions](https://docs.stripe.com/api/checkout/sessions)

[PayPal refund API](https://developer.paypal.com/api/payments/v2/captures-refund) · [PayPal webhook verification](https://developer.paypal.com/api/rest/webhooks/rest/) · [Stripe refunds](https://docs.stripe.com/api/refunds/create) · [Stripe webhook signatures](https://docs.stripe.com/webhooks/signature)
