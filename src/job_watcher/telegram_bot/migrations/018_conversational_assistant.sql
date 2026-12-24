CREATE TABLE assistant_receipts (
    update_id bigint PRIMARY KEY REFERENCES bot_updates(update_id),
    owner_id text NOT NULL,
    message_id bigint,
    reply_to_message_id bigint,
    text_body text NOT NULL,
    accepted_at timestamptz NOT NULL
);
CREATE TABLE assistant_tasks (
    task_id uuid PRIMARY KEY,
    update_id bigint NOT NULL UNIQUE REFERENCES assistant_receipts(update_id),
    owner_id text NOT NULL,
    state text NOT NULL DEFAULT 'queued',
    revision integer NOT NULL DEFAULT 1 CHECK(revision>0),
    attempt_count integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL,
    lease_token uuid,
    lease_until timestamptz,
    settings jsonb NOT NULL,
    context jsonb,
    plan jsonb,
    result jsonb,
    provenance jsonb,
    question text,
    parent_task_id uuid REFERENCES assistant_tasks(task_id),
    cancel_requested boolean NOT NULL DEFAULT false,
    error_code text,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);
CREATE INDEX assistant_ready ON assistant_tasks(state,next_attempt_at,created_at);
CREATE TABLE assistant_actions (
    task_id uuid NOT NULL REFERENCES assistant_tasks(task_id),
    action_key text NOT NULL,
    kind text NOT NULL,
    state text NOT NULL DEFAULT 'queued',
    outcome jsonb,
    PRIMARY KEY(task_id,action_key)
);
CREATE TABLE assistant_usage (
    token uuid PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES assistant_tasks(task_id),
    started_at timestamptz NOT NULL,
    reserved_tokens integer NOT NULL,
    completed_at timestamptz,
    input_tokens integer,
    output_tokens integer,
    cached_input_tokens integer,
    error_code text
);
CREATE TABLE assistant_proposals (
    proposal_id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    task_id uuid NOT NULL REFERENCES assistant_tasks(task_id),
    action_key text NOT NULL,
    revision integer NOT NULL,
    manifest jsonb NOT NULL,
    manifest_sha256 text NOT NULL,
    redacted_diff text NOT NULL,
    state text NOT NULL DEFAULT 'ready_to_deploy',
    created_at timestamptz NOT NULL,
    UNIQUE(task_id,action_key,revision)
);
CREATE TABLE assistant_operations (
    operation_id uuid PRIMARY KEY,
    proposal_id uuid NOT NULL UNIQUE REFERENCES assistant_proposals(proposal_id),
    owner_id text NOT NULL,
    revision integer NOT NULL,
    manifest_sha256 text NOT NULL,
    state text NOT NULL DEFAULT 'queued',
    lease_token uuid,
    lease_until timestamptz,
    attempt_count integer NOT NULL DEFAULT 0,
    result jsonb,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);
CREATE TABLE assistant_tokens (
    token text PRIMARY KEY,
    owner_id text NOT NULL,
    chat_id bigint NOT NULL,
    bot_id bigint NOT NULL,
    action text NOT NULL,
    target jsonb NOT NULL,
    created_at timestamptz NOT NULL
);
ALTER TABLE outbound_parts ADD COLUMN assistant_task_id uuid REFERENCES assistant_tasks(task_id);
ALTER TABLE outbound_parts ADD COLUMN assistant_role text;
CREATE UNIQUE INDEX assistant_reply_once ON outbound_parts(assistant_task_id,assistant_role)
    WHERE assistant_task_id IS NOT NULL;
