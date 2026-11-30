CREATE SCHEMA nexus;
CREATE SCHEMA app;
CREATE TABLE nexus.state (
 singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton), version integer NOT NULL DEFAULT 0,
 mode text NOT NULL DEFAULT 'development', spec jsonb NOT NULL DEFAULT '{"resources":[]}',
 digest text NOT NULL DEFAULT ''
);
INSERT INTO nexus.state(singleton) VALUES(true);
CREATE TABLE nexus.versions (
 version integer PRIMARY KEY, spec jsonb NOT NULL, digest text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE nexus.receipts (
 digest text PRIMARY KEY, version integer NOT NULL
);
CREATE TABLE nexus.audit (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, event text NOT NULL, at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE nexus.idempotency (
 actor text NOT NULL, key text NOT NULL, signature text NOT NULL, result jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(actor,key)
);
