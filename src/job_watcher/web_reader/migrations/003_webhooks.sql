CREATE TABLE hirify_webhook_deliveries (
    delivery_id uuid PRIMARY KEY,
    body_hash text NOT NULL,
    event_type text NOT NULL,
    received_at timestamptz NOT NULL
);
CREATE TABLE hirify_job_ids (
    slug text PRIMARY KEY,
    vacancy_id bigint NOT NULL CHECK(vacancy_id>0)
);
