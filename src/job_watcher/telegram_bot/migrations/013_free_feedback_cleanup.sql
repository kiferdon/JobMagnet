CREATE TABLE vacancy_feedback (
    feedback_id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    vacancy_id uuid NOT NULL,
    vacancy_version bigint NOT NULL,
    payload jsonb NOT NULL,
    evaluation jsonb NOT NULL,
    UNIQUE(owner_id,vacancy_id,vacancy_version)
);
ALTER TABLE action_tokens ADD COLUMN control_part_id uuid REFERENCES outbound_parts(part_id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE outbound_parts ADD COLUMN transient_group_id uuid;
ALTER TABLE outbound_parts ADD COLUMN cleanup_requested_at timestamptz;
ALTER TABLE outbound_parts ADD COLUMN cleanup_completed_at timestamptz;
ALTER TABLE outbound_parts ADD COLUMN cleanup_outcome text CHECK(cleanup_outcome IN ('deleted','cleared','cancelled_unsent','unconfirmed'));
ALTER TABLE outbound_parts ADD COLUMN cleanup_message_id bigint;
ALTER TABLE outbound_parts DROP CONSTRAINT outbound_parts_operation_check;
ALTER TABLE outbound_parts ADD CHECK(operation IN ('send','edit','document','delete'));
CREATE UNIQUE INDEX one_part_cleanup ON outbound_parts(target_part_id) WHERE operation='delete';
