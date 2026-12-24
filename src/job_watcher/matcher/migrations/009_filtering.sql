CREATE TABLE publication_admission (
    source_id text NOT NULL,
    external_id text NOT NULL,
    source_revision bigint NOT NULL,
    content_hash text NOT NULL,
    policy_fingerprint text NOT NULL,
    state text NOT NULL CHECK(state IN ('admitted','locally_filtered')),
    reason text NOT NULL,
    template_hits jsonb NOT NULL,
    decided_at timestamptz NOT NULL,
    PRIMARY KEY(source_id,external_id,source_revision)
);
CREATE TABLE admission_overrides (
    source_id text NOT NULL,
    external_id text NOT NULL,
    source_revision bigint NOT NULL,
    content_hash text NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY(source_id,external_id,source_revision)
);
CREATE TABLE vacancy_processing (
    vacancy_id uuid PRIMARY KEY REFERENCES vacancies(vacancy_id),
    sequence bigserial NOT NULL UNIQUE,
    through_version bigint NOT NULL,
    state text NOT NULL CHECK(state IN ('ready','pending','locally_filtered','screened_out')),
    invalidated_through bigint NOT NULL DEFAULT -1,
    reason text NOT NULL,
    decided_at timestamptz NOT NULL
);
ALTER TABLE codex_jobs DROP CONSTRAINT codex_jobs_state_check;
ALTER TABLE codex_jobs ADD CHECK(state IN
    ('pending','processing','succeeded','superseded','failed','waiting_content','screened_out'));
ALTER TABLE codex_jobs ADD COLUMN content_url text;
ALTER TABLE codex_jobs ADD COLUMN force_evaluation boolean NOT NULL DEFAULT false;
ALTER TABLE codex_jobs ADD COLUMN cache_hit boolean NOT NULL DEFAULT false;
ALTER TABLE codex_jobs ADD COLUMN legacy_cache_key text;
ALTER TABLE codex_batches ADD COLUMN usage_known boolean NOT NULL DEFAULT false;
CREATE TABLE current_content_jobs (
    vacancy_id uuid NOT NULL REFERENCES vacancies(vacancy_id),
    content_url text NOT NULL,
    job_id uuid NOT NULL REFERENCES codex_jobs(job_id),
    PRIMARY KEY(vacancy_id,content_url)
);
CREATE TABLE codex_job_results (
    job_id uuid PRIMARY KEY REFERENCES codex_jobs(job_id),
    results jsonb NOT NULL
);
CREATE TABLE publication_content_bindings (
    source_id text NOT NULL,
    external_id text NOT NULL,
    source_revision bigint NOT NULL,
    content_url text,
    job_id uuid NOT NULL REFERENCES codex_jobs(job_id),
    PRIMARY KEY(source_id,external_id,source_revision)
);
CREATE TABLE codex_screenings (
    cache_key text PRIMARY KEY,
    decision jsonb NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE TABLE codex_batch_sources (
    token uuid NOT NULL REFERENCES codex_batches(token),
    job_id uuid NOT NULL,
    source_id text NOT NULL,
    weight numeric NOT NULL CHECK(weight>0 AND weight<=1),
    PRIMARY KEY(token,job_id,source_id)
);
