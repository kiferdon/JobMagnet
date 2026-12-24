CREATE TABLE api_vacancy_content (
    application_url text PRIMARY KEY,
    text_body text NOT NULL,
    fetched_at timestamptz NOT NULL
);
CREATE TABLE codex_jobs (
    job_id uuid PRIMARY KEY,
    vacancy_id uuid NOT NULL REFERENCES vacancies(vacancy_id),
    cache_key text NOT NULL,
    text_body text NOT NULL,
    state text NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','processing','succeeded','superseded','failed','waiting_content')),
    notify boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL,
    next_attempt_at timestamptz NOT NULL,
    attempts integer NOT NULL DEFAULT 0,
    lease_token uuid,
    lease_until timestamptz,
    last_error_code text,
    UNIQUE(vacancy_id,cache_key)
);
CREATE INDEX codex_ready ON codex_jobs(state,next_attempt_at,created_at);
CREATE TABLE codex_cache (
    cache_key text PRIMARY KEY,
    results jsonb NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE TABLE codex_batches (
    token uuid PRIMARY KEY,
    started_at timestamptz NOT NULL,
    completed_at timestamptz,
    item_count integer NOT NULL,
    input_tokens integer NOT NULL DEFAULT 0,
    cached_input_tokens integer NOT NULL DEFAULT 0,
    output_tokens integer NOT NULL DEFAULT 0,
    reserved_tokens integer NOT NULL DEFAULT 0,
    error_code text
);
CREATE TABLE codex_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    last_error_code text,
    next_attempt_at timestamptz
);
INSERT INTO codex_state(singleton) VALUES(true);
