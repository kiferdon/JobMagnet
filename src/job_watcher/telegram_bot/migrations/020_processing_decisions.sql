CREATE TABLE processing_decisions (
    vacancy_id uuid PRIMARY KEY,
    sequence bigint NOT NULL,
    through_version bigint NOT NULL,
    state text NOT NULL,
    payload jsonb NOT NULL,
    invalidated_through bigint NOT NULL DEFAULT -1
);
CREATE FUNCTION processing_current(value jsonb) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT NOT EXISTS(SELECT 1 FROM processing_decisions d
        WHERE d.vacancy_id::text=value->>'vacancy_id'
        AND d.invalidated_through >= (value->>'vacancy_version')::bigint)
$$;
