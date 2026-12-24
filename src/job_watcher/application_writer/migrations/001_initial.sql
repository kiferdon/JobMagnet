CREATE TABLE source_contents (
    canonical_url text NOT NULL,
    content_sha256 text NOT NULL,
    text_body text NOT NULL,
    fetched_at timestamptz NOT NULL,
    PRIMARY KEY(canonical_url,content_sha256)
);
CREATE TABLE application_contexts (
    vacancy_id uuid NOT NULL,
    vacancy_version bigint NOT NULL,
    payload jsonb NOT NULL,
    PRIMARY KEY(vacancy_id,vacancy_version)
);
CREATE TABLE draft_jobs (
    job_id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    session_id uuid NOT NULL,
    revision integer NOT NULL CHECK(revision>0),
    request jsonb NOT NULL,
    state text NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','processing','ready','waiting_content','waiting_information','waiting_access','failed')),
    phase text NOT NULL DEFAULT 'queued',
    state_version bigint NOT NULL DEFAULT 1,
    attempt_count integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL,
    lease_token uuid,
    lease_until timestamptz,
    input_snapshot jsonb,
    inference jsonb,
    result jsonb,
    error_code text,
    created_at timestamptz NOT NULL,
    UNIQUE(owner_id,session_id,revision)
);
CREATE INDEX draft_ready ON draft_jobs(state,next_attempt_at,created_at);
CREATE TABLE inference_attempts (
    token uuid PRIMARY KEY,
    job_id uuid NOT NULL REFERENCES draft_jobs(job_id),
    started_at timestamptz NOT NULL,
    reserved_tokens integer NOT NULL,
    input_tokens integer,
    output_tokens integer,
    completed_at timestamptz,
    error_code text
);
