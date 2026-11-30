CREATE SCHEMA IF NOT EXISTS nexus_control;
REVOKE ALL ON SCHEMA nexus_control FROM PUBLIC;
CREATE TABLE IF NOT EXISTS nexus_control.instance (
 singleton boolean PRIMARY KEY CHECK (singleton), seed bytea NOT NULL
);
CREATE TABLE IF NOT EXISTS nexus_control.projects (
 id text PRIMARY KEY, name text NOT NULL, status text NOT NULL DEFAULT 'provisioning',
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS nexus_control.keys (
 id text PRIMARY KEY, project text NOT NULL REFERENCES nexus_control.projects(id),
 digest bytea NOT NULL UNIQUE, role text NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS keys_project ON nexus_control.keys(project);
ALTER TABLE nexus_control.projects ADD COLUMN IF NOT EXISTS rate_limit integer NOT NULL DEFAULT 180000 CHECK (rate_limit BETWEEN 1 AND 1000000);

CREATE TABLE IF NOT EXISTS nexus_control.release_trust (
 singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
 generation bigint NOT NULL CHECK (generation > 0),
 root_digest text NOT NULL,
 digest text NOT NULL,
 bundle jsonb NOT NULL
);
ALTER TABLE nexus_control.projects ADD COLUMN IF NOT EXISTS family text;
ALTER TABLE nexus_control.projects ADD COLUMN IF NOT EXISTS environment text NOT NULL DEFAULT 'primary';
UPDATE nexus_control.projects SET family=id WHERE family IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS projects_family_env ON nexus_control.projects(family,environment);
ALTER TABLE nexus_control.projects ADD COLUMN IF NOT EXISTS creation_key_digest bytea;
ALTER TABLE nexus_control.projects ADD COLUMN IF NOT EXISTS creation_name text;
CREATE UNIQUE INDEX IF NOT EXISTS project_creation_key ON nexus_control.projects(creation_key_digest) WHERE creation_key_digest IS NOT NULL;
