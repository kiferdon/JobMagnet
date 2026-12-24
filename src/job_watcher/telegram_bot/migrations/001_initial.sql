CREATE TABLE evaluations (
    vacancy_id uuid NOT NULL,
    vacancy_version bigint NOT NULL CHECK (vacancy_version > 0),
    payload jsonb NOT NULL,
    PRIMARY KEY (vacancy_id, vacancy_version)
);
CREATE TABLE evaluation_heads (
    vacancy_id uuid PRIMARY KEY,
    vacancy_version bigint NOT NULL,
    FOREIGN KEY (vacancy_id, vacancy_version)
        REFERENCES evaluations (vacancy_id, vacancy_version)
);
CREATE TABLE pending_candidates (
    vacancy_id uuid PRIMARY KEY,
    vacancy_version bigint NOT NULL,
    payload jsonb NOT NULL,
    FOREIGN KEY (vacancy_id, vacancy_version)
        REFERENCES evaluations (vacancy_id, vacancy_version)
);
CREATE TABLE deliveries (
    delivery_id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    vacancy_id uuid NOT NULL,
    vacancy_version bigint NOT NULL,
    delivery_kind text NOT NULL CHECK (delivery_kind = 'urgent'),
    committed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (owner_id, vacancy_id, delivery_kind),
    FOREIGN KEY (vacancy_id, vacancy_version)
        REFERENCES evaluations (vacancy_id, vacancy_version)
);
CREATE TABLE local_messages (
    delivery_id uuid PRIMARY KEY REFERENCES deliveries (delivery_id),
    body text NOT NULL
);
