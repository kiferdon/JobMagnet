ALTER TABLE description_requests ADD COLUMN retrieval_generation bigint NOT NULL DEFAULT 0 CHECK(retrieval_generation>=0);
ALTER TABLE description_requests DROP CONSTRAINT description_requests_state_check;
ALTER TABLE description_requests ADD CHECK(state IN ('pending','retrying','fetched','cached','failed','listing','discovery','superseded'));
CREATE TABLE link_discovery_snapshots (
    snapshot_id uuid PRIMARY KEY,
    request_id uuid NOT NULL UNIQUE,
    source_id text NOT NULL,
    parent_external_id text NOT NULL,
    scope_url text NOT NULL,
    generation bigint NOT NULL CHECK(generation>0),
    payload jsonb NOT NULL,
    recorded_at timestamptz NOT NULL
);
CREATE TABLE link_discovery_heads (
    source_id text NOT NULL,
    parent_external_id text NOT NULL,
    scope_url text NOT NULL,
    parent_revision bigint NOT NULL,
    parent_hash text NOT NULL,
    generation bigint NOT NULL CHECK(generation>0),
    request_id uuid NOT NULL,
    snapshot_id uuid REFERENCES link_discovery_snapshots(snapshot_id),
    status text NOT NULL CHECK(status IN ('pending','complete','partial','failed')),
    updated_at timestamptz NOT NULL,
    PRIMARY KEY(source_id,parent_external_id,scope_url)
);
CREATE TABLE link_discovery_edges (
    snapshot_id uuid NOT NULL REFERENCES link_discovery_snapshots(snapshot_id),
    candidate_url text NOT NULL,
    source_id text NOT NULL,
    external_id text NOT NULL,
    vacancy_id uuid NOT NULL REFERENCES vacancies(vacancy_id),
    evidence jsonb NOT NULL,
    PRIMARY KEY(snapshot_id,candidate_url)
);
CREATE INDEX link_discovery_edges_binding ON link_discovery_edges(source_id,external_id);
-- Separate discovery-owned container state from local triage so a later complete
-- post description can restore its own binding without exposing a digest body.
ALTER TABLE source_post_heads ADD COLUMN discovery_container boolean NOT NULL DEFAULT false;
-- A post-link child of a multi-link digest is hidden (not retired) while its
-- current discovery observation is links-only, so later refreshes stay admissible.
ALTER TABLE opportunity_links ADD COLUMN discovery_container boolean NOT NULL DEFAULT false;
-- Creation time of the slot's current request; bounds expiry refresh to one per
-- stale observation even when a cache hit returns the same old observation.
-- The default keeps a pre-013 matcher insert valid during rollback.
ALTER TABLE description_requests ADD COLUMN requested_at timestamptz;
UPDATE description_requests SET requested_at=updated_at;
ALTER TABLE description_requests ALTER COLUMN requested_at SET DEFAULT now(),
    ALTER COLUMN requested_at SET NOT NULL;
