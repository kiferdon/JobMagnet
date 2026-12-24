CREATE TABLE source_post_heads (
    source_id text NOT NULL,
    external_id text NOT NULL,
    source_revision bigint NOT NULL,
    content_hash text NOT NULL,
    payload jsonb NOT NULL,
    kind text NOT NULL,
    container boolean NOT NULL DEFAULT false,
    processing_error text,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY(source_id,external_id)
);
CREATE TABLE opportunity_links (
    source_id text NOT NULL,
    external_id text NOT NULL,
    parent_external_id text NOT NULL,
    parent_revision bigint NOT NULL,
    parent_hash text NOT NULL,
    content_key text NOT NULL,
    active boolean NOT NULL,
    kind text NOT NULL,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY(source_id,external_id)
);
CREATE INDEX opportunity_links_parent ON opportunity_links(source_id,parent_external_id);
CREATE INDEX opportunity_links_content ON opportunity_links(content_key) WHERE active;
