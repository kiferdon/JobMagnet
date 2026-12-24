-- Keep over-budget, current jobs available when the owner increases the limit.
ALTER TABLE codex_jobs ADD COLUMN minimum_input_characters integer
    CHECK (minimum_input_characters > 0);

UPDATE codex_jobs j SET state='pending',next_attempt_at=now(),last_error_code=NULL,
    last_error_detail=NULL
WHERE j.state='failed' AND j.last_error_code='codex_input_too_large'
  AND EXISTS(SELECT 1 FROM current_content_jobs c WHERE c.job_id=j.job_id);
