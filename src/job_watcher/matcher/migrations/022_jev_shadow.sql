-- Jev shadow pre-filter: what TypeSafe Jev would decide for each distinct text a
-- Codex job assesses. Nothing here affects matching or delivery; reports compare
-- it with the Codex outcome of the same job. One row per vacancy and text.
CREATE TABLE jev_shadow (
    job_id uuid PRIMARY KEY REFERENCES codex_jobs(job_id) ON DELETE CASCADE,
    vacancy_id uuid NOT NULL,
    text_sha256 text NOT NULL CHECK(text_sha256 ~ '^[0-9a-f]{64}$'),
    state text NOT NULL DEFAULT 'pending'
        CHECK(state IN ('pending','processing','succeeded','failed')),
    created_at timestamptz NOT NULL,
    next_attempt_at timestamptz NOT NULL,
    attempts integer NOT NULL DEFAULT 0,
    lease_token uuid,
    lease_until timestamptz,
    last_error_code text
        CHECK(last_error_code IS NULL OR last_error_code ~ '^[a-z][a-z0-9_]{0,99}$'),
    completed_at timestamptz,
    model text CHECK(model IS NULL OR length(model) <= 100),
    input_tokens integer CHECK(input_tokens IS NULL OR input_tokens >= 0),
    send boolean,
    reason text CHECK(reason IS NULL OR reason ~ '^[a-z_]{1,40}$'),
    send_lenient boolean,
    reason_lenient text CHECK(reason_lenient IS NULL OR reason_lenient ~ '^[a-z_]{1,40}$'),
    best_score numeric(4,2),
    results jsonb,
    answers jsonb,
    UNIQUE(vacancy_id, text_sha256)
);
CREATE INDEX jev_shadow_ready ON jev_shadow(next_attempt_at) WHERE state = 'pending';
CREATE INDEX jev_shadow_lease ON jev_shadow(lease_token) WHERE state = 'processing';
CREATE INDEX jev_shadow_completed ON jev_shadow(completed_at) WHERE state = 'succeeded';
