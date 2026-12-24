-- Read-only view for owner `/do` questions; only application_writer_assistant
-- (granted by bootstrap) may select it. Identifiers only, never CV content.
CREATE VIEW assistant_cv_jobs WITH (security_barrier) AS
SELECT job_id, session_id, revision,
    (request->'context'->>'vacancy_id')::uuid AS vacancy_id,
    (request->'context'->>'vacancy_version')::bigint AS vacancy_version,
    request->>'template_id' AS template_id,
    (request->>'template_version')::integer AS template_version,
    request->>'language' AS language,
    state, error_code, created_at,
    (SELECT (a->>'artifact_id')::uuid FROM jsonb_array_elements(COALESCE(result->'artifacts','[]'::jsonb)) a
        WHERE a->>'kind'='pdf' LIMIT 1) AS pdf_artifact_id
FROM draft_jobs;

COMMENT ON VIEW assistant_cv_jobs IS
    'CV generation jobs: one row per revision. state: queued, processing, ready, waiting_content, waiting_information, waiting_access, failed';
COMMENT ON COLUMN assistant_cv_jobs.revision IS 'Revision within the CV session; 1 is the first draft';
COMMENT ON COLUMN assistant_cv_jobs.pdf_artifact_id IS 'Artifact ID of the generated PDF when ready';
