-- Compare as uuid so each check is a primary-key lookup. The text comparison
-- scanned every decision per call and made digest planning take minutes.
-- A malformed id is never current-invalidated, exactly as before.
CREATE OR REPLACE FUNCTION processing_current(value jsonb) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT NOT EXISTS(SELECT 1 FROM processing_decisions d
        WHERE d.vacancy_id=CASE WHEN value->>'vacancy_id'
            ~* '^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$'
            THEN (value->>'vacancy_id')::uuid END
        AND d.invalidated_through >= (value->>'vacancy_version')::bigint)
$$;
