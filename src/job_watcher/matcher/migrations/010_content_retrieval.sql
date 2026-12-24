CREATE TABLE vacancy_descriptions (
    content_key text PRIMARY KEY,
    origin text NOT NULL CHECK(origin IN ('telegram_post','original_page')),
    text_body text NOT NULL,
    content_sha256 text NOT NULL,
    fetched_at timestamptz NOT NULL,
    quality text NOT NULL CHECK(quality IN ('complete','post_fallback','fragment')),
    metadata jsonb NOT NULL
);
CREATE TABLE content_url_aliases (
    alias_url text PRIMARY KEY,
    content_key text NOT NULL REFERENCES vacancy_descriptions(content_key),
    verified_at timestamptz NOT NULL
);
CREATE TABLE description_requests (
    request_id uuid PRIMARY KEY,
    vacancy_id uuid NOT NULL REFERENCES vacancies(vacancy_id),
    source_id text NOT NULL,
    external_id text NOT NULL,
    source_revision bigint NOT NULL,
    source_hash text NOT NULL,
    target_url text NOT NULL,
    state text NOT NULL CHECK(state IN ('pending','retrying','fetched','cached','failed','listing','superseded')),
    payload jsonb NOT NULL,
    result jsonb,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    UNIQUE(source_id,external_id,source_revision,target_url)
);
CREATE INDEX description_requests_vacancy ON description_requests(vacancy_id,state);
ALTER TABLE application_source_versions ADD COLUMN content_metadata jsonb NOT NULL DEFAULT '{}';
ALTER TABLE codex_job_context ADD COLUMN content_metadata jsonb NOT NULL DEFAULT '{}';
