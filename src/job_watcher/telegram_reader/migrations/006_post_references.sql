-- Specific allowlisted post reads stay separate from normal ingestion/cursors.
CREATE TABLE telegram_reference_jobs (
    request_id uuid PRIMARY KEY,
    request_hash text NOT NULL CHECK(request_hash ~ '^[0-9a-f]{64}$'),
    payload jsonb NOT NULL,
    correlation_id uuid NOT NULL,
    requested_at timestamptz NOT NULL,
    next_attempt_at timestamptz NOT NULL,
    state text NOT NULL CHECK(state IN ('pending','processing','succeeded','failed')),
    attempts integer NOT NULL DEFAULT 0 CHECK(attempts>=0),
    lease_token uuid,
    lease_until timestamptz,
    last_error_code text,
    result jsonb,
    CHECK((lease_token IS NULL)=(lease_until IS NULL)),
    CHECK((state='processing')=(lease_token IS NOT NULL))
);
CREATE INDEX telegram_reference_ready ON telegram_reference_jobs(state,next_attempt_at,requested_at);
CREATE TABLE telegram_reference_snapshots (
    source_id text NOT NULL,
    external_id text NOT NULL,
    source_revision bigint NOT NULL CHECK(source_revision>0),
    content_hash text NOT NULL CHECK(content_hash ~ '^[0-9a-f]{64}$'),
    payload jsonb NOT NULL,
    fetched_at timestamptz NOT NULL,
    PRIMARY KEY(source_id,external_id,source_revision)
);
