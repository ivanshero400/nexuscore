# Application identity

Fetch `GET /v1/projects/{id}/auth/providers` to discover available methods. Fetch `GET /v1/projects/{id}/auth/instructions?method=email` for a compact implementation recipe. Other guide names are `oauth`, `phone` and `passkeys`. All routes below use that project's `/auth/` prefix. Send JSON request bodies.

### Email, password and one-time links

| Request | Body | Result |
| --- | --- | --- |
| POST register | email, password | Sends a confirmation challenge. A new password requires at least 12 characters and at most 256 bytes. |
| POST magic | email | Sends a passwordless sign-in challenge. The first successful sign-in creates the account. |
| POST recover | email | Sends a recovery challenge. |
| POST verify | token, original password for registration, new password for recovery | Completes the challenge and issues a session. Password recovery revokes existing sessions and passkeys. |
| POST login | email, password | Issues a session for a verified password account. |
| GET me | Bearer session | Returns the authenticated user. |
| POST logout | Bearer session | Revokes the current session. |

After a scripted logical restore, existing email bindings are held for operator review and saved password verifiers are cleared. The current core returns the generic acknowledgement without issuing a challenge for registration, magic-link and recovery requests to a held address. Once the original account's current mailbox is independently confirmed, the account holder follows the ordinary recovery flow above. The per-project email instructions and `GET /v1/guides/restore-passwords` expose this protocol to clients. [Restore email and password access](backup.md#restore-email-and-password-access)

For local testing set `NEXUS_AUTH_DEV_MAILBOX` to an absolute private directory owned by the server user. The application writes one mode-0600 JSON file per message. Read its token locally and POST it to `verify`. Configure a writable directory explicitly when the container filesystem is read-only.

For delivery use implicit TLS SMTP. Set `NEXUS_SMTP_ADDR` (host and port, commonly 465), `NEXUS_SMTP_FROM`, and optionally `NEXUS_SMTP_USER` and `NEXUS_SMTP_PASSWORD`. Set `NEXUS_AUTH_<PROJECT_ID_IN_UPPERCASE>_LINK_URL` to the HTTPS frontend that handles that project’s sign-in. An operator-controlled shared frontend can be set in `NEXUS_AUTH_LINK_URL` as the default. A configured local mailbox receives messages in preference to SMTP. Use an operator-controlled frontend when multiple projects share the installation. Its URL fragment carries `project`, `purpose` and `token`. Remove the fragment from browser history, ask the user to confirm the operation and send the token to that project's verification route. Challenges expire after ten minutes.

### Delivery failures and interrupted requests

Registration, magic links and password recovery reserve a challenge before sending email. The core activates the link only after the configured mail sender confirms acceptance and the database records it. When a request returns `503 mail_unavailable`, allow the user to request a fresh link after delivery recovers. A message can reach the receiver even if the relay acknowledgement is lost. If the sender stops before activation, that link stays unusable. If only the application's HTTP response is lost, activation may already have committed.

Each address can have four outstanding challenges per project. Pending delivery counts toward this limit. A rejected delivery normally releases its slot immediately. A process crash can leave a reservation until its original ten-minute expiry. Existing sessions continue to work during a mail outage. Password recovery invalidates other outstanding links, including deliveries still being confirmed.

During a rolling upgrade, route new `register`, `magic` and `recover` requests to upgraded replicas as soon as they are ready. Older issuers retain their previous delivery behavior until replaced. Existing unexpired links keep their original validity and ten-minute deadline.

### Social sign-in

Project settings use `NEXUS_AUTH_<PROJECT_ID_IN_UPPERCASE>_<PROVIDER>_` as a prefix. Providers are `GOOGLE`, `FACEBOOK`, `X` and `OIDC`. Supply `CLIENT_ID`, `CLIENT_SECRET` and a provider-specific HTTPS `REDIRECT_URL` registered with that provider. Custom OIDC additionally requires `ISSUER`. Inject these variables into the core service's process environment. For Compose set them in a private env file referenced by a local override's `services.core.env_file`.

1. POST `oauth_start` with `{"provider":"google"}`. Store the returned `binding` and `state` in the initiating tab's session storage or a trusted server session. Navigate to `authorization_url`.
2. In the application's registered callback, compare the returned state against that stored value. POST `oauth_finish` with `provider`, `code`, `state` and the original binding. Remove the query from history and clear the transient values. The response contains a project session.
3. Google and custom OIDC use signed identity tokens. Facebook and X use the provider's authenticated current-user endpoint. Accounts are identified by immutable provider subject within the provider app and project. Linking existing password and social identities requires an additional explicit account-linking feature.

The core consumes a matching state before exchanging its authorization code. Clear the stored callback values after each finish attempt. A refused or expired grant returns `401 invalid_credentials`. A temporary token service outage, rate limit or rejected client configuration returns `503 identity_unavailable`. Preserve valid local sessions during an issuer outage. Once the provider or its configuration recovers, begin a new `oauth_start` flow.

OIDC discovery uses `client_secret_basic` when the issuer omits its authentication methods or advertises Basic. An issuer requiring credentials in the POST body must advertise `client_secret_post` without Basic. Discovery rejects an explicit list containing no supported method. Each finish submits the grant at most once.

[Google OpenID Connect](https://developers.google.com/identity/openid-connect/openid-connect) · [Facebook Login](https://developers.facebook.com/docs/facebook-login/guides/advanced/manual-flow/) · [X authorization code flow](https://docs.x.com/fundamentals/authentication/oauth-2-0/authorization-code)

### Phone

Configure `NEXUS_AUTH_<PROJECT_ID_IN_UPPERCASE>_TWILIO_ACCOUNT_SID`, `_AUTH_TOKEN` and `_VERIFY_SERVICE`, keeping the full `TWILIO_` prefix on each suffix. POST `phone_start` with an E.164 `phone`, then POST `phone_finish` with the returned `challenge` and the SMS `code`. Verify charges may apply when an operator enables credentials and the route is called. `TWILIO_MAX_PER_HOUR` defaults to 30 starts per project per UTC clock hour. Configure the same limit on every replica. Every API replica that serves the migrated project shares that allowance, even when its PostgreSQL session uses a different time zone. For example, after the limit is reached at 12:45 UTC, the next allowance begins at 13:00 UTC. Each number can have three current challenges, each accepting up to five attempts. [Twilio Verify](https://www.twilio.com/docs/verify/api/verification-check)

During the first upgrade from local-hour accounting, send project creation to an updated core. At startup it migrates existing active and archived projects. Until that finishes, keep SMS traffic to older replicas paused. A project with recent recorded usage that could overlap the current UTC hour returns `429 auth_rate_limited` for new starts until the next UTC hour. The migration preserves its counts, and existing challenges can still be verified. A new project or one with no overlapping usage can start immediately. On a migrated project, older and newer replicas use the same UTC allowance.

When the provider call fails or returns a non-pending verification, the core releases that request’s per-number slot. A dispatched start still counts toward the project’s hourly send limit because the provider may have sent the SMS. If the core stops before cleanup, or the caller loses a successful start response, the slot can remain until its original ten-minute deadline. Use the challenge returned by a successful start with `phone_finish`. When a start returns `503 identity_unavailable`, check provider availability and the project’s server-side credentials, then start again after recovery. A `429 auth_rate_limited` can come from the provider or a local budget. An incorrect code returns `401 invalid_credentials`. Each check forwarded to the provider counts toward the challenge’s five attempts, including a check that ends in a provider error. An SMS outage does not revoke local sessions.

After a scripted logical restore, a configured project's `phone_start` can return `429 auth_rate_limited` before any SMS is sent, even when the snapshot shows unused quota. Resume at the first UTC hour boundary strictly after the restore cutoff. Obtain a fresh challenge and use the normal verification flow. [SMS send budget after logical restore](backup.md#sms-send-budget-after-logical-restore)

### Passkeys

Set `NEXUS_AUTH_<PROJECT_ID_IN_UPPERCASE>_PASSKEY_ORIGIN` to the exact HTTPS origin of your application, e.g. `https://app.example.com`. Its hostname becomes the RP ID. Enrollment and removal require an end-user session issued within the last five minutes.

1. POST `passkey_register_start` with the bearer session. Pass `options.publicKey` through `PublicKeyCredential.parseCreationOptionsFromJSON()` and call `navigator.credentials.create({publicKey})`. POST `passkey_register_finish` with the original `challenge` and the returned credential's `toJSON()`, using the same bearer session.
2. POST `passkey_login_start`, convert `options.publicKey` using `PublicKeyCredential.parseRequestOptionsFromJSON()`, and call `navigator.credentials.get({publicKey})`. POST `passkey_login_finish` with `challenge` and `credential`. A verified assertion issues a project session. On browsers lacking these conversion helpers use an equivalent WebAuthn client library.
3. GET `passkeys` to list the current user's credential IDs. POST `passkey_remove` with `id` to remove one. Each user can register up to sixteen credentials.

A scripted logical restore clears all server-side passkey registrations in active and archived projects. The credential may remain on the user’s device. To enroll again, independently reauthenticate the original account with a currently approved method and use its fresh session for step 1. Ordinary core restarts and upgrades preserve registrations. [Passkeys after logical restore](backup.md#enroll-a-new-passkey-after-logical-restore)

Registration checks the sixteen-key limit at both start and finish. Two enrollment flows can start while one slot remains. The first successful finish takes the slot and the other returns `409 passkey_limit`. Display the registered keys and let the user select one to remove. After a slot is free, begin a new registration. A failed finish at the limit consumes its challenge. Show enrollment as complete only after the API confirms registration.

### Using a session with project data

Send `Authorization: Bearer <access_token>`. Sessions last eight hours. In the default session mode, a resource with an `owner_field` referencing a required UUID field permits end-user CRUD on that user's rows. The server assigns it from the authenticated user. Mark the owner field private to omit it from responses. References to other owned resources require matching ownership. In this mode resources without an owner field deny application sessions. Use a confidential backend to operate service credentials. Put the exact frontend origin in the core's CORS allowlist for cross-origin browser calls.

Projects with `session_access` set to `assigned_role` require the user's assigned policy for record access. Where a resource declares an owner, the session must also match that owner. An explicitly granted resource without an owner field uses the policy's row match. Editors can assign and revoke roles for existing sessions. [Account roles](account-roles.md)

### Session checks from a shared backend

The core uses the connection's source IP for its per-replica limits. Applications behind one proxy can therefore share these limits across projects. The outer IP request limit also applies to every route.

| Request | Budget on an upgraded API replica |
| --- | --- |
| `GET /auth/me` | Verifies the bearer session on every request. Before verification, the replica allows 60 failed or outstanding lookups per source IP in a fixed minute. Successful verification releases its slot immediately, including when the project quota subsequently returns 429. Each successful read uses the project's configured data-request quota and leaves sign-in capacity available. |
| `POST /auth/logout` | Has an independent allowance of 60 requests per source IP per minute and consumes no project data quota. An admitted repeat with the same well-formed token returns the same `{"revoked":true}` response after revocation. |
| Other `/auth` actions | Share one allowance of 60 requests per source IP per minute on each replica, across projects. |

A source authentication limit returns `429 auth_rate_limited`. Exhausting the project's shared quota returns `429 rate_limited`. Both budget responses include `Retry-After: 60`. The outer IP limit can also return `rate_limited`. Wait before retrying a session read. For a state-changing operation, reconcile its outcome and let the caller decide whether to retry.

During rolling upgrades, older replicas continue counting session checks and logout against their legacy shared authentication budget until replaced.
