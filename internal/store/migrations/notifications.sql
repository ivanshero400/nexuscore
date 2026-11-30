CREATE TABLE IF NOT EXISTS nexus.notifications (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    recipient uuid NOT NULL REFERENCES nexus.auth_users(id) ON DELETE CASCADE,
    title text NOT NULL CHECK (octet_length(title) BETWEEN 1 AND 160),
    body text NOT NULL CHECK (octet_length(body) BETWEEN 1 AND 4096),
    actor text NOT NULL,
    idem text NOT NULL,
    digest text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    read_at timestamptz,
    UNIQUE(actor,idem)
);
CREATE INDEX IF NOT EXISTS notifications_inbox ON nexus.notifications(recipient,created_at DESC,id DESC);
