CREATE TABLE application_contexts (
    vacancy_id uuid NOT NULL,
    vacancy_version bigint NOT NULL,
    payload jsonb NOT NULL,
    PRIMARY KEY(vacancy_id,vacancy_version)
);
CREATE TABLE application_events (
    event_id uuid PRIMARY KEY,
    kind text NOT NULL,
    payload jsonb NOT NULL,
    occurred_at timestamptz NOT NULL
);
