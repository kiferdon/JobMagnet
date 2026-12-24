-- Rare ambiguous text-only publications share the existing inference allowance.
ALTER TABLE codex_batches DROP CONSTRAINT codex_batches_purpose_check;
ALTER TABLE codex_batches ADD CONSTRAINT codex_batches_purpose_check
    CHECK(purpose IN ('matching','feedback','post_triage'));

CREATE TABLE post_triage_jobs (
    source_id text NOT NULL,
    external_id text NOT NULL,
    source_revision bigint NOT NULL CHECK(source_revision>0),
    content_hash text NOT NULL CHECK(content_hash ~ '^[0-9a-f]{64}$'),
    payload jsonb NOT NULL,
    state text NOT NULL CHECK(state IN
        ('pending','processing','succeeded','uncertain','failed','superseded')),
    decision jsonb,
    created_at timestamptz NOT NULL,
    next_attempt_at timestamptz NOT NULL,
    attempts integer NOT NULL DEFAULT 0 CHECK(attempts>=0),
    lease_token uuid,
    lease_until timestamptz,
    last_error_code text,
    PRIMARY KEY(source_id,external_id,source_revision),
    CHECK((lease_token IS NULL)=(lease_until IS NULL)),
    CHECK((state='processing')=(lease_token IS NOT NULL)),
    CHECK(state NOT IN ('succeeded','uncertain','failed') OR decision IS NOT NULL)
);
CREATE INDEX post_triage_ready ON post_triage_jobs(state,next_attempt_at,created_at);
CREATE UNIQUE INDEX post_triage_lease ON post_triage_jobs(lease_token)
    WHERE lease_token IS NOT NULL;
