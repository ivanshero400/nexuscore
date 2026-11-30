CREATE TABLE IF NOT EXISTS nexus.removal_approvals (
    approval_digest text PRIMARY KEY,
    project text NOT NULL,
    mode text NOT NULL,
    base_version integer NOT NULL,
    base_digest text NOT NULL,
    target_digest text NOT NULL,
    engine_digest text NOT NULL,
    backup_reference text NOT NULL,
    approved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL,
    consumed_at timestamptz
);

-- Only the privileged operator connection can issue an approval. The schema
-- migrator gets one fixed operation that can move a live approval to consumed.
CREATE OR REPLACE FUNCTION nexus.consume_removal_approval(
    text, text, text, integer, text, text, text
) RETURNS SETOF text
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path=pg_catalog AS $$
    UPDATE nexus.removal_approvals AS a SET consumed_at=clock_timestamp()
    WHERE a.approval_digest=$1 AND a.project=$2 AND a.mode=$3
      AND a.base_version=$4 AND a.base_digest=$5 AND a.target_digest=$6 AND a.engine_digest=$7
      AND a.consumed_at IS NULL AND a.expires_at>clock_timestamp()
    RETURNING a.engine_digest;
$$;
REVOKE ALL ON FUNCTION nexus.consume_removal_approval(text,text,text,integer,text,text,text) FROM PUBLIC;
