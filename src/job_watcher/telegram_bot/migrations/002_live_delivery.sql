ALTER TABLE evaluations ADD COLUMN payload_schema_version integer NOT NULL DEFAULT 1 CHECK (payload_schema_version IN (1,2));
ALTER TABLE deliveries ADD COLUMN transport text NOT NULL DEFAULT 'local' CHECK (transport IN ('local','telegram'));
ALTER TABLE deliveries DROP CONSTRAINT deliveries_owner_id_vacancy_id_delivery_kind_key;
ALTER TABLE deliveries ADD UNIQUE (owner_id,vacancy_id,delivery_kind,transport);
CREATE TABLE bot_control (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    owner_user_id bigint NOT NULL,
    destination_chat_id bigint NOT NULL,
    notification_bot_id bigint NOT NULL,
    bound boolean NOT NULL DEFAULT false,
    paused boolean NOT NULL DEFAULT false
);
CREATE TABLE bot_updates (
    update_id bigint PRIMARY KEY,
    command text NOT NULL,
    accepted_at timestamptz NOT NULL
);
CREATE TABLE bot_poll_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    next_update_id bigint NOT NULL DEFAULT 0,
    next_retry_at timestamptz,
    last_error_code text
);
CREATE TABLE live_delivery_snapshots (
    snapshot_id uuid PRIMARY KEY,
    delivery_id uuid NOT NULL REFERENCES deliveries(delivery_id),
    vacancy_version bigint NOT NULL,
    payload jsonb NOT NULL,
    selected boolean NOT NULL DEFAULT true,
    UNIQUE(delivery_id,vacancy_version),
    UNIQUE(snapshot_id,delivery_id)
);
CREATE UNIQUE INDEX one_selected_snapshot ON live_delivery_snapshots(delivery_id) WHERE selected;
CREATE TABLE outbound_parts (
    part_id uuid PRIMARY KEY,
    delivery_id uuid REFERENCES deliveries(delivery_id),
    snapshot_id uuid,
    bot_update_id bigint REFERENCES bot_updates(update_id),
    purpose text NOT NULL CHECK (purpose IN ('alert','control')),
    part_index integer NOT NULL CHECK(part_index>=0),
    destination_chat_id bigint NOT NULL,
    notification_bot_id bigint NOT NULL,
    body text NOT NULL,
    origin_event_id uuid NOT NULL,
    correlation_id uuid NOT NULL,
    state text NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','sending','sent','uncertain','failed','superseded')),
    attempt_count integer NOT NULL DEFAULT 0 CHECK(attempt_count>=0),
    next_attempt_at timestamptz NOT NULL,
    lease_token uuid,
    lease_expires_at timestamptz,
    request_started_at timestamptz,
    sent_at timestamptz,
    telegram_message_id bigint,
    last_error_code text,
    created_at timestamptz NOT NULL,
    FOREIGN KEY(snapshot_id,delivery_id) REFERENCES live_delivery_snapshots(snapshot_id,delivery_id),
    CHECK((purpose='alert' AND delivery_id IS NOT NULL AND snapshot_id IS NOT NULL AND bot_update_id IS NULL)
        OR (purpose='control' AND delivery_id IS NULL AND snapshot_id IS NULL AND bot_update_id IS NOT NULL)),
    UNIQUE(snapshot_id,part_index),
    UNIQUE(bot_update_id,part_index)
);
CREATE INDEX outbound_due ON outbound_parts(state,next_attempt_at);
CREATE TABLE outbound_attempts (
    part_id uuid NOT NULL REFERENCES outbound_parts(part_id),
    attempt integer NOT NULL,
    token uuid NOT NULL,
    started_at timestamptz NOT NULL,
    completed_at timestamptz,
    outcome text,
    PRIMARY KEY(part_id,attempt)
);
