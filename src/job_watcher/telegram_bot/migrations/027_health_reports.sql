-- Weekly system health reports. The bot owns the schedule and asks the matcher
-- (health.report.requested); the matcher answers with aggregate figures
-- (health.report.computed). The bot keeps each answer as an immutable snapshot
-- with its own delivery counts and sends it through durable outbound parts.
CREATE TABLE health_report_schedule_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    fingerprint text NOT NULL,
    next_run_at timestamptz NOT NULL
);

CREATE TABLE health_reports (
    request_id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    trigger text NOT NULL CHECK(trigger IN ('scheduled','manual')),
    scheduled_at timestamptz,
    requested_at timestamptz NOT NULL,
    window_end timestamptz NOT NULL,
    window_days integer NOT NULL CHECK(window_days BETWEEN 1 AND 31),
    bot_update_id bigint REFERENCES bot_updates(update_id),
    state text NOT NULL DEFAULT 'requested' CHECK(state IN ('requested','ready','sent')),
    received_at timestamptz,
    snapshot jsonb CHECK(snapshot IS NULL OR jsonb_typeof(snapshot)='object'),
    bot_counts jsonb CHECK(bot_counts IS NULL OR jsonb_typeof(bot_counts)='object'),
    body text,
    CHECK((trigger='scheduled') = (scheduled_at IS NOT NULL)),
    CHECK((state='requested') = (snapshot IS NULL))
);
CREATE UNIQUE INDEX health_reports_scheduled_once ON health_reports(owner_id,scheduled_at)
    WHERE trigger='scheduled';
CREATE INDEX health_reports_requested ON health_reports(requested_at DESC);

ALTER TABLE outbound_parts ADD COLUMN health_report_id uuid REFERENCES health_reports(request_id);
ALTER TABLE outbound_parts DROP CONSTRAINT outbound_parts_purpose_check;
ALTER TABLE outbound_parts DROP CONSTRAINT outbound_parts_check;
ALTER TABLE outbound_parts ADD CONSTRAINT outbound_parts_purpose_check
    CHECK(purpose IN ('alert','control','digest','preparation','lifecycle','health'));
ALTER TABLE outbound_parts ADD CONSTRAINT outbound_parts_check CHECK(
    (purpose='alert' AND delivery_id IS NOT NULL AND snapshot_id IS NOT NULL AND bot_update_id IS NULL AND digest_run_id IS NULL)
    OR (purpose='control' AND delivery_id IS NULL AND snapshot_id IS NULL AND bot_update_id IS NOT NULL AND digest_run_id IS NULL)
    OR (purpose='digest' AND delivery_id IS NULL AND snapshot_id IS NULL AND bot_update_id IS NULL AND digest_run_id IS NOT NULL)
    OR (purpose='preparation' AND delivery_id IS NULL AND snapshot_id IS NULL AND bot_update_id IS NULL AND digest_run_id IS NULL AND session_id IS NOT NULL)
    OR (purpose='lifecycle' AND delivery_id IS NULL AND snapshot_id IS NULL AND bot_update_id IS NULL AND digest_run_id IS NULL AND session_id IS NULL)
    OR (purpose='health' AND delivery_id IS NULL AND snapshot_id IS NULL AND bot_update_id IS NULL AND digest_run_id IS NULL AND session_id IS NULL)
);
ALTER TABLE outbound_parts ADD CONSTRAINT health_report_identity CHECK(
    (purpose='health') = (health_report_id IS NOT NULL)
);
CREATE UNIQUE INDEX health_report_part_order ON outbound_parts(health_report_id,part_index)
    WHERE health_report_id IS NOT NULL;
