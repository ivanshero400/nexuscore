CREATE TABLE IF NOT EXISTS nexus_control.vault_key(
  singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
  verifier bytea NOT NULL CHECK(octet_length(verifier)=32)
);
CREATE TABLE IF NOT EXISTS nexus_control.project_secrets(
  project text NOT NULL REFERENCES nexus_control.projects(id) ON DELETE CASCADE,
  name text NOT NULL,
  revision bigint NOT NULL CHECK(revision>0),
  ciphertext bytea NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(project,name)
);
CREATE TABLE IF NOT EXISTS nexus_control.secret_audit(
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  project text NOT NULL REFERENCES nexus_control.projects(id) ON DELETE CASCADE,
  name text NOT NULL,
  action text NOT NULL,
  actor text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
