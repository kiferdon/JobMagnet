-- The raw Codex answer of a matching batch that failed validation, kept for diagnosis.
-- It may quote vacancy text and resume facts, so it stays in the matcher schema and
-- never in logs. Bounded: the response is capped in size, rows expire after 14 days
-- and only the newest 100 are kept (enforced on insert).
CREATE TABLE codex_rejected_responses (
    token uuid PRIMARY KEY REFERENCES codex_batches(token),
    recorded_at timestamptz NOT NULL,
    -- job_id -> rejection slug, for the items that failed.
    details jsonb NOT NULL CHECK(jsonb_typeof(details)='object'),
    -- profile_id -> version the batch was validated against.
    profile_versions jsonb NOT NULL CHECK(jsonb_typeof(profile_versions)='object'),
    response text NOT NULL CHECK(length(response)<=100000),
    truncated boolean NOT NULL
);
CREATE INDEX codex_rejected_responses_recorded ON codex_rejected_responses(recorded_at);
