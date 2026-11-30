CREATE TABLE IF NOT EXISTS nexus.auth_users (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  email text UNIQUE,
  password_hash bytea,
  password_salt bytea,
  created_at timestamptz NOT NULL DEFAULT now(),
  CHECK ((password_hash IS NULL) = (password_salt IS NULL))
);
-- Reserved historical addresses can be reattached only by the recovery operator.
-- Keep this definition in sync with the offline ops/restore.sh.
CREATE TABLE IF NOT EXISTS nexus.auth_email_reviews (
  user_id uuid PRIMARY KEY REFERENCES nexus.auth_users(id) ON DELETE CASCADE,
  email text NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS nexus.auth_user_roles (
  user_id uuid PRIMARY KEY REFERENCES nexus.auth_users(id) ON DELETE CASCADE,
  role text NOT NULL CHECK (role COLLATE "C" ~ '^[a-z][a-z0-9_]{0,47}$')
);
CREATE INDEX IF NOT EXISTS auth_user_roles_role ON nexus.auth_user_roles(role);
-- Pending restore decisions are never a source of runtime account roles.
-- Keep this definition in sync with the standalone, offline ops/restore.sh.
CREATE TABLE IF NOT EXISTS nexus.auth_role_reviews (
  user_id uuid PRIMARY KEY REFERENCES nexus.auth_users(id) ON DELETE CASCADE,
  role text NOT NULL CHECK (role COLLATE "C" ~ '^[a-z][a-z0-9_]{0,47}$')
);
CREATE TABLE IF NOT EXISTS nexus.auth_sessions (
  digest bytea PRIMARY KEY,
  user_id uuid NOT NULL REFERENCES nexus.auth_users(id) ON DELETE CASCADE,
  expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS auth_sessions_user ON nexus.auth_sessions(user_id);
CREATE INDEX IF NOT EXISTS auth_sessions_expiry ON nexus.auth_sessions(expires_at);
CREATE TABLE IF NOT EXISTS nexus.auth_challenges (
  digest bytea PRIMARY KEY,
  email text NOT NULL,
  purpose text NOT NULL CHECK (purpose IN ('register','magic','recover')),
  pending_hash bytea,
  pending_salt bytea,
  expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS auth_challenges_email ON nexus.auth_challenges(email);
CREATE INDEX IF NOT EXISTS auth_challenges_expiry ON nexus.auth_challenges(expires_at);
CREATE TABLE IF NOT EXISTS nexus.auth_oauth_state(
  digest bytea PRIMARY KEY,
  binding_digest bytea NOT NULL,
  provider text NOT NULL,
  realm text NOT NULL,
  nonce text NOT NULL,
  expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS auth_oauth_expiry ON nexus.auth_oauth_state(expires_at);
CREATE TABLE IF NOT EXISTS nexus.auth_federated(
  realm text NOT NULL,
  subject text NOT NULL,
  user_id uuid NOT NULL REFERENCES nexus.auth_users(id) ON DELETE CASCADE,
  PRIMARY KEY(realm,subject)
);

ALTER TABLE nexus.auth_users ALTER COLUMN email DROP NOT NULL;
CREATE TABLE IF NOT EXISTS nexus.auth_phone(
  digest bytea PRIMARY KEY,
  phone text NOT NULL,
  realm text NOT NULL,
  attempts integer NOT NULL DEFAULT 0,
  expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS auth_phone_limit ON nexus.auth_phone(phone,expires_at);
CREATE TABLE IF NOT EXISTS nexus.auth_passkeys(
  id bytea PRIMARY KEY,
  user_id uuid NOT NULL REFERENCES nexus.auth_users(id) ON DELETE CASCADE,
  credential jsonb NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS auth_passkeys_user ON nexus.auth_passkeys(user_id);
CREATE TABLE IF NOT EXISTS nexus.auth_passkey_flow(
  digest bytea PRIMARY KEY,
  kind text NOT NULL,
  session_digest bytea NOT NULL,
  ceremony jsonb NOT NULL,
  expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS auth_passkey_flow_expiry ON nexus.auth_passkey_flow(expires_at);
CREATE TABLE IF NOT EXISTS nexus.auth_phone_usage(
  hour timestamptz PRIMARY KEY, messages integer NOT NULL
);
