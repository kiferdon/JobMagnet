CREATE TABLE monitor_publications (
    source_id text NOT NULL,
    external_id text NOT NULL,
    source_revision integer NOT NULL,
    event_id uuid,
    pending_key text NOT NULL,
    vacancy_id uuid REFERENCES vacancies(vacancy_id),
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    payload jsonb NOT NULL,
    PRIMARY KEY(source_id,external_id,source_revision)
);
CREATE INDEX monitor_publications_vacancy ON monitor_publications(vacancy_id);
CREATE INDEX monitor_publications_received ON monitor_publications(received_at DESC);
