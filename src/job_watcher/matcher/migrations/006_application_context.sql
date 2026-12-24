CREATE TABLE application_source_versions (
    canonical_url text NOT NULL,
    content_sha256 text NOT NULL CHECK(content_sha256 ~ '^[0-9a-f]{64}$'),
    text_body text NOT NULL,
    fetched_at timestamptz NOT NULL,
    original_url text,
    PRIMARY KEY(canonical_url,content_sha256)
);
CREATE TABLE codex_job_context (
    job_id uuid PRIMARY KEY REFERENCES codex_jobs(job_id),
    canonical_url text NOT NULL,
    content_sha256 text NOT NULL,
    fetched_at timestamptz NOT NULL,
    original_url text,
    FOREIGN KEY(canonical_url,content_sha256)
        REFERENCES application_source_versions(canonical_url,content_sha256)
);
CREATE TABLE application_contexts (
    vacancy_id uuid NOT NULL,
    vacancy_version bigint NOT NULL,
    payload jsonb NOT NULL,
    PRIMARY KEY(vacancy_id,vacancy_version)
);
