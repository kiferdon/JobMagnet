ALTER TABLE draft_jobs ADD COLUMN repair_count integer NOT NULL DEFAULT 0 CHECK(repair_count BETWEEN 0 AND 1);
ALTER TABLE inference_attempts ADD COLUMN response jsonb;
