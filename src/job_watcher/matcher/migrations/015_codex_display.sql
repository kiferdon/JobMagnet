-- Display-only job title and employer quotes from one exact assessed description.
-- Keyed by the description hash: they depend on the text, not on profiles or rules.
CREATE TABLE codex_display (
    content_sha256 text PRIMARY KEY CHECK(content_sha256 ~ '^[0-9a-f]{64}$'),
    display jsonb NOT NULL CHECK(jsonb_typeof(display)='object'),
    recorded_at timestamptz NOT NULL
);
