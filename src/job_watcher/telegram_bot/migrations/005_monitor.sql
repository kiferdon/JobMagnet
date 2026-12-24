CREATE TABLE monitor_sessions (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    generation uuid NOT NULL,
    enabled boolean NOT NULL DEFAULT true,
    anchor_part_id uuid REFERENCES outbound_parts(part_id),
    desired_revision bigint NOT NULL DEFAULT 1,
    confirmed_revision bigint NOT NULL DEFAULT 0,
    confirmed_hash text NOT NULL,
    pending_revision bigint,
    pending_body text,
    attempt_count integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL,
    lease_token uuid,
    lease_expires_at timestamptz,
    last_error_code text
);
CREATE TABLE monitor_attempts (
    token uuid PRIMARY KEY,
    generation uuid NOT NULL,
    revision bigint NOT NULL,
    started_at timestamptz NOT NULL,
    completed_at timestamptz,
    outcome text
);
