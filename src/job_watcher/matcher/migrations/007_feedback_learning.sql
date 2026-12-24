CREATE TABLE feedback_owner (singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),owner_id text NOT NULL);
CREATE TABLE feedback_inputs (
    feedback_id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    revision bigint NOT NULL,
    payload jsonb NOT NULL,
    previous_context jsonb,
    interpretation jsonb,
    state text NOT NULL CHECK(state IN ('pending','processing','succeeded','clarification','withdrawn','failed')),
    attempts integer NOT NULL DEFAULT 0,
    lease_token uuid,
    lease_until timestamptz,
    next_attempt_at timestamptz NOT NULL,
    last_error_code text
);
CREATE TABLE feedback_rules (
    rule_id text PRIMARY KEY,
    feedback_id uuid NOT NULL REFERENCES feedback_inputs(feedback_id),
    owner_id text NOT NULL,
    revision bigint NOT NULL,
    mode text NOT NULL CHECK(mode IN ('hard','soft')),
    condition text NOT NULL,
    profile_ids jsonb NOT NULL,
    active boolean NOT NULL DEFAULT true
);
ALTER TABLE codex_jobs ADD COLUMN feedback_rules jsonb NOT NULL DEFAULT '[]';
ALTER TABLE codex_jobs ADD COLUMN base_cache_key text;
ALTER TABLE codex_batches ADD COLUMN purpose text NOT NULL DEFAULT 'matching' CHECK(purpose IN ('matching','feedback'));
