ALTER TABLE preparation_sessions ADD COLUMN anchor_message_id bigint;
ALTER TABLE outbound_parts ADD COLUMN operation text NOT NULL DEFAULT 'send' CHECK(operation IN ('send','edit','document'));
ALTER TABLE outbound_parts ADD COLUMN target_part_id uuid REFERENCES outbound_parts(part_id);
ALTER TABLE outbound_parts ADD COLUMN artifact jsonb;
ALTER TABLE outbound_parts ADD COLUMN generation_job_id uuid REFERENCES preparation_jobs(job_id);
ALTER TABLE outbound_parts ADD COLUMN automatic_result boolean NOT NULL DEFAULT false;
CREATE UNIQUE INDEX one_automatic_result ON outbound_parts(generation_job_id) WHERE automatic_result;

ALTER TABLE preparation_sessions ADD COLUMN details jsonb;
