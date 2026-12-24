CREATE TABLE resume_catalog (
    owner_id text PRIMARY KEY,
    templates jsonb NOT NULL,
    published_at timestamptz NOT NULL
);
CREATE TABLE selector_snapshots (
    snapshot_id uuid PRIMARY KEY,
    manual boolean NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE TABLE preparation_sessions (
    session_id uuid PRIMARY KEY,
    short_id text UNIQUE NOT NULL,
    owner_id text NOT NULL,
    destination_chat_id bigint NOT NULL,
    notification_bot_id bigint NOT NULL,
    vacancy_id uuid NOT NULL,
    vacancy_version bigint NOT NULL,
    evaluation jsonb NOT NULL,
    origin_part_id uuid REFERENCES outbound_parts(part_id),
    anchor_part_id uuid,
    template_id text,
    template_version integer,
    language text NOT NULL CHECK(language IN ('en','ru')),
    selection_reason text NOT NULL,
    generation_state text NOT NULL DEFAULT 'draft',
    current_job_id uuid,
    revision integer NOT NULL DEFAULT 0,
    state_version bigint NOT NULL DEFAULT 0,
    result jsonb,
    disclosure_version integer,
    created_at timestamptz NOT NULL,
    UNIQUE(owner_id,destination_chat_id,notification_bot_id,origin_part_id,vacancy_id,vacancy_version)
);
CREATE TABLE preparation_jobs (
    job_id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES preparation_sessions(session_id),
    revision integer NOT NULL,
    request jsonb NOT NULL,
    state text NOT NULL DEFAULT 'queued',
    state_version bigint NOT NULL DEFAULT 0,
    result jsonb,
    delivered_at timestamptz,
    reviewed_at timestamptz,
    UNIQUE(session_id,revision)
);
CREATE TABLE action_tokens (
    token text PRIMARY KEY,
    owner_id text NOT NULL,
    destination_chat_id bigint NOT NULL,
    notification_bot_id bigint NOT NULL,
    action text NOT NULL,
    session_id uuid REFERENCES preparation_sessions(session_id),
    origin_part_id uuid REFERENCES outbound_parts(part_id) DEFERRABLE INITIALLY DEFERRED,
    target jsonb NOT NULL,
    created_at timestamptz NOT NULL
);
ALTER TABLE outbound_parts ADD COLUMN reply_markup jsonb;
ALTER TABLE outbound_parts ADD COLUMN reply_part_id uuid REFERENCES outbound_parts(part_id);
ALTER TABLE outbound_parts ADD COLUMN session_id uuid REFERENCES preparation_sessions(session_id);
ALTER TABLE outbound_parts ADD COLUMN preparation_role text;
ALTER TABLE outbound_parts ADD COLUMN entry_map jsonb;
ALTER TABLE outbound_parts DROP CONSTRAINT outbound_parts_purpose_check;
ALTER TABLE outbound_parts DROP CONSTRAINT outbound_parts_check;
ALTER TABLE outbound_parts ADD CHECK(purpose IN ('alert','control','digest','preparation'));
ALTER TABLE outbound_parts ADD CHECK(
    (purpose='alert' AND delivery_id IS NOT NULL AND snapshot_id IS NOT NULL AND bot_update_id IS NULL AND digest_run_id IS NULL)
    OR (purpose='control' AND delivery_id IS NULL AND snapshot_id IS NULL AND bot_update_id IS NOT NULL AND digest_run_id IS NULL)
    OR (purpose='digest' AND delivery_id IS NULL AND snapshot_id IS NULL AND bot_update_id IS NULL AND digest_run_id IS NOT NULL)
    OR (purpose='preparation' AND delivery_id IS NULL AND snapshot_id IS NULL AND bot_update_id IS NULL AND digest_run_id IS NULL AND session_id IS NOT NULL)
);
CREATE TABLE preparation_prompts (
    part_id uuid PRIMARY KEY REFERENCES outbound_parts(part_id),
    session_id uuid NOT NULL REFERENCES preparation_sessions(session_id),
    job_id uuid,
    kind text NOT NULL,
    consumed_at timestamptz
);
