CREATE TABLE digest_schedule_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    schedule_version integer NOT NULL,
    fingerprint text NOT NULL,
    next_run_at timestamptz NOT NULL
);
CREATE TABLE digest_runs (
    run_id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    schedule_version integer NOT NULL,
    scheduled_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL,
    policy_fingerprint text NOT NULL,
    payload jsonb NOT NULL,
    state text NOT NULL DEFAULT 'ready' CHECK(state IN ('ready','sent','superseded')),
    UNIQUE(owner_id,schedule_version,scheduled_at)
);
CREATE TABLE digest_members (
    vacancy_id uuid PRIMARY KEY,
    vacancy_version bigint NOT NULL,
    run_id uuid NOT NULL REFERENCES digest_runs(run_id),
    FOREIGN KEY(vacancy_id,vacancy_version) REFERENCES evaluations(vacancy_id,vacancy_version)
);
ALTER TABLE outbound_parts ADD COLUMN digest_run_id uuid REFERENCES digest_runs(run_id);
ALTER TABLE outbound_parts DROP CONSTRAINT outbound_parts_purpose_check;
ALTER TABLE outbound_parts DROP CONSTRAINT outbound_parts_check;
ALTER TABLE outbound_parts ADD CHECK(purpose IN ('alert','control','digest'));
ALTER TABLE outbound_parts ADD CHECK(
    (purpose='alert' AND delivery_id IS NOT NULL AND snapshot_id IS NOT NULL AND bot_update_id IS NULL AND digest_run_id IS NULL)
    OR (purpose='control' AND delivery_id IS NULL AND snapshot_id IS NULL AND bot_update_id IS NOT NULL AND digest_run_id IS NULL)
    OR (purpose='digest' AND delivery_id IS NULL AND snapshot_id IS NULL AND bot_update_id IS NULL AND digest_run_id IS NOT NULL)
);
CREATE UNIQUE INDEX digest_part_order ON outbound_parts(digest_run_id,part_index) WHERE digest_run_id IS NOT NULL;
