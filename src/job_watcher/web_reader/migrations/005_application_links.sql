CREATE TABLE application_destinations (
    vacancy_id bigint PRIMARY KEY,
    payload jsonb NOT NULL,
    checked_at timestamptz NOT NULL
);
