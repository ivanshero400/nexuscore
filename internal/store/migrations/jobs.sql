CREATE TABLE IF NOT EXISTS nexus.jobs (
    id text PRIMARY KEY,
    channel text NOT NULL,
    actor text NOT NULL,
    idem text NOT NULL,
    digest text NOT NULL,
    payload jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('queued','running','done','failed')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 5),
    available_at timestamptz NOT NULL,
    lease_until timestamptz,
    lease_owner text,
    lease_digest text,
    created_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    UNIQUE (actor,idem)
);
CREATE INDEX IF NOT EXISTS jobs_ready ON nexus.jobs(channel,available_at,created_at) WHERE status IN ('queued','running');
