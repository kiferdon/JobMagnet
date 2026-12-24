-- Automatic re-requests of source retrievals that ended on a transient network
-- failure. One row per matcher-owned retrieval slot bounds the attempts.
CREATE TABLE retrieval_recovery (
    source_id text NOT NULL,
    external_id text NOT NULL,
    source_revision bigint NOT NULL,
    target_url text NOT NULL,
    attempts integer NOT NULL CHECK(attempts>0),
    last_attempt_at timestamptz NOT NULL,
    last_outcome text NOT NULL,
    PRIMARY KEY(source_id,external_id,source_revision,target_url)
);
