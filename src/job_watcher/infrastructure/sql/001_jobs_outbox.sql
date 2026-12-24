CREATE TABLE outbox (
    event_id uuid PRIMARY KEY,
    routing_key text NOT NULL,
    body bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    published_at timestamptz,
    lease_token uuid,
    lease_expires_at timestamptz
);
CREATE INDEX outbox_pending ON outbox (created_at) WHERE published_at IS NULL;

CREATE TABLE jobs (
    event_id uuid PRIMARY KEY,
    routing_key text NOT NULL,
    body bytea NOT NULL,
    state text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'processing', 'completed', 'failed')),
    attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    next_attempt_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    lease_token uuid,
    lease_expires_at timestamptz,
    last_error_code text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX jobs_due ON jobs (state, next_attempt_at);

CREATE TABLE quarantine (
    id uuid PRIMARY KEY,
    message_hash text NOT NULL,
    routing_key text NOT NULL,
    reason text NOT NULL,
    raw_body bytea CHECK (octet_length(raw_body) <= 1048576),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
