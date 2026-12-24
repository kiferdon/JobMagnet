ALTER TABLE draft_jobs ADD COLUMN validation jsonb;
ALTER TABLE draft_jobs ADD COLUMN correction_count integer NOT NULL DEFAULT 0
    CHECK(correction_count BETWEEN 0 AND 10);
ALTER TABLE inference_attempts ADD COLUMN kind text NOT NULL DEFAULT 'generation'
    CHECK(kind IN ('generation','review','correction','layout'));
ALTER TABLE inference_attempts ADD COLUMN input_sha256 text;
