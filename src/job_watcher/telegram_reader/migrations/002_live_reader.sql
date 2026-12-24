CREATE TABLE telegram_source_state (
    source_id text PRIMARY KEY,
    peer_id bigint NOT NULL UNIQUE,
    initialized boolean NOT NULL DEFAULT true,
    baseline_id bigint NOT NULL CHECK (baseline_id >= 0),
    history_cursor bigint NOT NULL CHECK (history_cursor >= baseline_id),
    last_success_at timestamptz,
    last_edit_scan_at timestamptz,
    next_retry_at timestamptz,
    consecutive_failures integer NOT NULL DEFAULT 0,
    last_error_code text
);
CREATE TABLE telegram_message_state (
    source_id text NOT NULL REFERENCES telegram_source_state(source_id),
    external_id text NOT NULL,
    content_hash text NOT NULL,
    source_revision bigint NOT NULL,
    source_edited_at timestamptz,
    published_at timestamptz,
    last_checked_at timestamptz NOT NULL,
    unavailable boolean NOT NULL DEFAULT false,
    PRIMARY KEY (source_id, external_id),
    FOREIGN KEY (source_id, external_id, source_revision)
        REFERENCES publications(source_id, external_id, source_revision)
);
