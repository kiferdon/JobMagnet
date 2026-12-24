ALTER TABLE bot_poll_state ADD COLUMN last_success_at timestamptz;

ALTER TABLE outbound_parts ADD COLUMN lifecycle_run_id uuid;
ALTER TABLE outbound_parts ADD COLUMN lifecycle_phase text;
ALTER TABLE outbound_parts DROP CONSTRAINT outbound_parts_purpose_check;
ALTER TABLE outbound_parts DROP CONSTRAINT outbound_parts_check;
ALTER TABLE outbound_parts ADD CHECK(purpose IN ('alert','control','digest','preparation','lifecycle'));
ALTER TABLE outbound_parts ADD CHECK(
    (purpose='alert' AND delivery_id IS NOT NULL AND snapshot_id IS NOT NULL AND bot_update_id IS NULL AND digest_run_id IS NULL)
    OR (purpose='control' AND delivery_id IS NULL AND snapshot_id IS NULL AND bot_update_id IS NOT NULL AND digest_run_id IS NULL)
    OR (purpose='digest' AND delivery_id IS NULL AND snapshot_id IS NULL AND bot_update_id IS NULL AND digest_run_id IS NOT NULL)
    OR (purpose='preparation' AND delivery_id IS NULL AND snapshot_id IS NULL AND bot_update_id IS NULL AND digest_run_id IS NULL AND session_id IS NOT NULL)
    OR (purpose='lifecycle' AND delivery_id IS NULL AND snapshot_id IS NULL AND bot_update_id IS NULL AND digest_run_id IS NULL AND session_id IS NULL)
);
ALTER TABLE outbound_parts ADD CONSTRAINT lifecycle_identity CHECK(
    (purpose='lifecycle' AND lifecycle_run_id IS NOT NULL AND lifecycle_phase IS NOT NULL AND lifecycle_phase IN ('startup','shutdown'))
    OR (purpose!='lifecycle' AND lifecycle_run_id IS NULL AND lifecycle_phase IS NULL)
);
CREATE UNIQUE INDEX lifecycle_once ON outbound_parts(lifecycle_run_id,lifecycle_phase)
    WHERE purpose='lifecycle';
