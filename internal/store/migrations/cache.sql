CREATE TABLE IF NOT EXISTS nexus.cache_entries (
    namespace text NOT NULL,
    key text NOT NULL,
    value bytea NOT NULL CHECK (octet_length(value)<=16384),
    version text NOT NULL,
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (namespace,key)
);
CREATE INDEX IF NOT EXISTS cache_expiry ON nexus.cache_entries(expires_at);
