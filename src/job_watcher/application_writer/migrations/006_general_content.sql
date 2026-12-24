-- Keep legacy source_contents untouched; general contexts pin independent
-- publication provenance as well as the exact immutable body hash.
CREATE TABLE source_content_provenance (
    canonical_url text NOT NULL,
    content_sha256 text NOT NULL,
    origin text NOT NULL CHECK(origin IN ('telegram_post','original_page')),
    source_key text NOT NULL,
    source_revision bigint NOT NULL CHECK(source_revision >= 0),
    source_hash text NOT NULL,
    quality text NOT NULL CHECK(quality IN ('complete','post_fallback','fragment')),
    fetched_at timestamptz NOT NULL,
    PRIMARY KEY(canonical_url,content_sha256,origin,source_key,source_revision,source_hash),
    FOREIGN KEY(canonical_url,content_sha256) REFERENCES source_contents(canonical_url,content_sha256)
);
CREATE INDEX source_content_revision ON source_content_provenance(origin,source_key,source_revision);
