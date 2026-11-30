package identity

// guide is deliberately selective so an application generator can request a
// single implementation recipe without retrieving credentials or unrelated APIs.
func guide(method string) (any, error) {
	g := map[string]any{"method": method, "base": "/v1/projects/{id}/auth/", "format": "application/json", "session": "Send access_token as Authorization: Bearer to project data routes. A session expires after 28800 seconds. GET me verifies the session on every request and returns the user. POST logout revokes it."}
	g["session_limits"] = map[string]string{
		"me":         "Per API replica and connection-source IP, a fixed minute allows 60 failed or outstanding lookups. Successful verification frees its slot even when the project later returns 429. An admitted verified read uses the shared project data quota and leaves sign-in capacity available.",
		"logout":     "Separate 60/min per source IP per replica, outside the project data quota. An admitted repeat with the same well-formed token returns revoked=true.",
		"other_auth": "All other auth actions share 60/min per source IP per replica across projects. The outer IP request limit still applies to every route.",
		"throttling": "Source authentication limits return 429 auth_rate_limited. The project quota returns 429 rate_limited. Both budget responses carry Retry-After: 60. The outer limit can also return rate_limited. Wait before retrying a read. Reconcile state changes before an explicit retry.",
		"upgrade":    "Older replicas continue applying their legacy shared auth budget to session checks and logout until upgraded.",
	}
	switch method {
	case "email":
		g["logical_restore"] = "Saved passwords are cleared and snapshot mailboxes are held. A held register, magic or recover request receives the generic acknowledgement. Get /v1/guides/restore-passwords for private operator confirmation and the new-password flow."
		g["steps"] = []string{"POST register with email and a password of at least 12 characters; POST magic with only email for passwordless sign-in; POST recover with only email for account recovery.", "Read the token from the application link fragment and remove the fragment from browser history. On explicit user action POST verify with token; include the original password for registration or a new password for recovery.", "Use POST login with email and password after verified registration."}
		g["delivery"] = "A link can be used once delivery is confirmed and the core activates it. After mail_unavailable, request a fresh link when delivery recovers. If a request is interrupted, use a confirmed link or request a fresh one. Existing sessions continue during a delivery outage."
		g["example"] = map[string]string{"email": "person@example.test", "password": "<user chosen passphrase>"}
		g["operator"] = []string{"Set NEXUS_AUTH_<PROJECT_ID_UPPER>_LINK_URL to that project’s HTTPS frontend, or NEXUS_AUTH_LINK_URL for the operator-managed default. Configure NEXUS_SMTP_ADDR, NEXUS_SMTP_FROM and optionally NEXUS_SMTP_USER / NEXUS_SMTP_PASSWORD. For local development use NEXUS_AUTH_DEV_MAILBOX with a private absolute directory."}
	case "oauth":
		g["steps"] = []string{"GET providers. Choose one enabled provider: google, facebook, x, or oidc.", "POST oauth_start with provider. Keep state and binding in the originating tab's session storage or trusted backend session. Navigate to authorization_url.", "At the registered redirect URL compare state with the stored value. POST oauth_finish with provider, returned code, stored state and binding. Clear the stored values after the finish attempt."}
		g["example"] = map[string]string{"provider": "google"}
		g["finish_errors"] = map[string]string{
			"identity_unavailable": "HTTP 503. A token service outage or provider configuration can prevent new sign-ins. Keep valid local sessions. After service recovers start a fresh oauth_start flow.",
			"invalid_credentials":  "HTTP 401. Discard the callback. Ask the user to start a fresh sign-in.",
		}
		g["operator"] = []string{"Set NEXUS_AUTH_<PROJECT_ID_UPPER>_<PROVIDER_UPPER>_CLIENT_ID, CLIENT_SECRET, REDIRECT_URL using that same prefix. Use a distinct HTTPS redirect per provider. For custom OIDC also set ISSUER. Discovery defaults to client_secret_basic. An issuer requiring client_secret_post must advertise it."}
		g["identity"] = "Provider subjects are scoped to issuer, app and project. Matching email addresses across methods remain separate accounts."
	case "phone":
		g["quota_upgrade"] = "During the first upgrade from local-hour accounting, pause SMS traffic to older cores and send project creation to an updated core. Once startup has migrated the active and archived projects, old and new replicas share each project’s UTC allowance. A legacy usage entry that could overlap the current UTC hour holds new starts until the next UTC hour. Existing challenges can still be verified. Fresh and idle projects can start immediately."
		g["logical_restore"] = "Fence all source SMS writers before running ops/restore.sh and keep them fenced through cutover. The updated restore script installs UTC quota accounting on active and archived projects and records one cutoff. A phone_start in a UTC hour beginning at or before that instant returns 429 auth_rate_limited before contacting the provider. Request a fresh challenge at the first UTC hour boundary strictly after the cutoff. Physical recovery requires reconciling the provider’s send records. See GET /v1/guides/backup-recovery."
		g["steps"] = []string{"POST phone_start with phone in E.164 format; retain returned challenge.", "After SMS receipt POST phone_finish with challenge and code. A successful confirmation returns a project session."}
		g["recovery"] = map[string]string{
			"identity_unavailable": "HTTP 503. The verification service or its project credentials need attention. After recovery, start again if no challenge was returned. Existing sessions remain usable.",
			"auth_rate_limited":    "HTTP 429. Wait before requesting another code. Every outbound start counts toward the project hourly budget, even if delivery is uncertain.",
			"invalid_credentials":  "HTTP 401. A rejected code or expired challenge cannot create a session.",
		}
		g["example"] = map[string]string{"phone": "+12025550101"}
		g["operator"] = []string{"Configure NEXUS_AUTH_<PROJECT_ID_UPPER>_TWILIO_ACCOUNT_SID, AUTH_TOKEN and VERIFY_SERVICE under the same TWILIO_ prefix. MAX_PER_HOUR defaults to 30 SMS verification starts across the project per UTC clock hour. Set the same limit on every replica. Migrated projects share one usage counter per UTC hour across replicas. A provider-accepted request can incur an SMS charge."}
	case "passkeys":
		g["logical_restore"] = "ops/restore.sh removes every snapshot passkey registration in active and archived projects. An ordinary core restart or upgrade preserves registrations. After independently authenticating to the original account with a currently approved method, use the same fresh session for registration. For held email accounts follow GET /v1/guides/restore-passwords. See GET /v1/guides/backup-recovery for physical recovery."
		g["steps"] = []string{"Sign in within the last five minutes. With that bearer session POST passkey_register_start to obtain challenge and options.publicKey.", "Call navigator.credentials.create({publicKey:PublicKeyCredential.parseCreationOptionsFromJSON(options.publicKey)}). POST passkey_register_finish with challenge and credential.toJSON(), using the same bearer session.", "For login POST passkey_login_start, use parseRequestOptionsFromJSON and navigator.credentials.get, then POST passkey_login_finish with challenge and credential.toJSON().", "With a recent session GET passkeys to list IDs; POST passkey_remove with id to revoke one."}
		g["enrollment"] = map[string]any{"max_credentials": maxPasskeys, "passkey_limit": "HTTP 409 at start or finish. With a recent session list registered passkeys, let the user choose one to remove, then begin a fresh registration. A rejected finish consumes its challenge."}
		g["operator"] = []string{"Set NEXUS_AUTH_<PROJECT_ID_UPPER>_PASSKEY_ORIGIN to the exact HTTPS origin hosting the WebAuthn application. The RP ID is its hostname."}
	default:
		return nil, fault(400, "invalid_input", "Select email, oauth, phone or passkeys.")
	}
	return g, nil
}
