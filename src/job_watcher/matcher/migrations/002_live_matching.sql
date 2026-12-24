ALTER TABLE observations ADD COLUMN payload_schema_version integer NOT NULL DEFAULT 1
    CHECK (payload_schema_version IN (1,2));
CREATE TABLE live_evaluations (
    vacancy_id uuid NOT NULL,
    vacancy_version bigint NOT NULL,
    input_fingerprint text NOT NULL,
    payload jsonb NOT NULL,
    PRIMARY KEY (vacancy_id,vacancy_version),
    FOREIGN KEY (vacancy_id,vacancy_version)
        REFERENCES vacancy_versions(vacancy_id,vacancy_version)
);
