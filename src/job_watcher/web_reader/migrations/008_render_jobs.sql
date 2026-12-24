-- Durable queue for optional sandboxed rendering of render_required shells.
-- request_id is the original description request; render_id is the idempotency
-- key sent to the gateway. At most one row may hold the global render slot.
CREATE TABLE render_jobs (
    request_id uuid PRIMARY KEY,
    render_id uuid NOT NULL UNIQUE,
    routing_key text NOT NULL,
    body bytea NOT NULL,
    url text NOT NULL,
    host text NOT NULL,
    redirects jsonb NOT NULL DEFAULT '[]'::jsonb,
    state text NOT NULL CHECK (state IN ('pending', 'leased', 'completed', 'failed')),
    attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    next_attempt_at timestamptz NOT NULL,
    lease_token uuid,
    lease_expires_at timestamptz,
    host_reserved_until timestamptz,
    last_error_code text,
    provenance jsonb,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    CHECK ((state = 'leased') = (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL))
);
CREATE UNIQUE INDEX render_jobs_single_slot ON render_jobs ((true)) WHERE state = 'leased';
CREATE INDEX render_jobs_due ON render_jobs (next_attempt_at) WHERE state = 'pending';
