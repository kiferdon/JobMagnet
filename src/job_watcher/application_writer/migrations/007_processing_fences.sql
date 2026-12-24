CREATE TABLE vacancy_processing_fences (
    vacancy_id uuid PRIMARY KEY,
    sequence bigint NOT NULL,
    invalidated_through bigint NOT NULL
);
