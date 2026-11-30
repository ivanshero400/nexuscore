CREATE TABLE IF NOT EXISTS nexus.payment_receipts (
    provider text NOT NULL,
    event_id text NOT NULL,
    event_type text NOT NULL,
    object_id text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (provider,event_id)
);
