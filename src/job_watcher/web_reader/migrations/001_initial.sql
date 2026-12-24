CREATE TABLE publications (
    source_id text NOT NULL,
    external_id text NOT NULL,
    source_revision bigint NOT NULL CHECK (source_revision > 0),
    content_hash text NOT NULL,
    payload jsonb NOT NULL,
    ingest_sequence bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    PRIMARY KEY (source_id, external_id, source_revision)
);
CREATE TABLE publication_heads (
    source_id text NOT NULL,
    external_id text NOT NULL,
    source_revision bigint NOT NULL,
    PRIMARY KEY (source_id, external_id),
    FOREIGN KEY (source_id, external_id, source_revision)
        REFERENCES publications (source_id, external_id, source_revision)
);
CREATE TABLE source_cursors (
    source_id text PRIMARY KEY,
    ingest_sequence bigint NOT NULL CHECK (ingest_sequence >= 0)
);
