CREATE TABLE IF NOT EXISTS nexus.files (
    id text PRIMARY KEY CHECK (id ~ '^[0-9a-f]{64}$'),
    name text NOT NULL,
    content bytea NOT NULL CHECK (octet_length(content) BETWEEN 1 AND 1048576),
    size integer GENERATED ALWAYS AS (octet_length(content)) STORED,
    created_at timestamptz NOT NULL DEFAULT now()
);
