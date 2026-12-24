-- A Codex job whose content retrieval ended without usable text is terminal
-- (content_unavailable) instead of waiting for content forever. A later request
-- (automatic recovery or an owner retry) re-enqueues the vacancy as usual.
ALTER TABLE codex_jobs DROP CONSTRAINT codex_jobs_state_check;
ALTER TABLE codex_jobs ADD CHECK(state IN
    ('pending','processing','succeeded','superseded','failed','waiting_content',
     'content_unavailable','screened_out'));

-- Existing waits whose every request for the same content is final. Jobs without
-- any request (legacy content mode) keep waiting for API content.
UPDATE codex_jobs j SET state='content_unavailable'
WHERE j.state='waiting_content'
  AND EXISTS(SELECT 1 FROM description_requests d WHERE d.target_url=j.content_url)
  AND NOT EXISTS(
    SELECT 1 FROM description_requests d
    LEFT JOIN observation_heads h USING(source_id,external_id,source_revision)
    LEFT JOIN retrieval_recovery r USING(source_id,external_id,source_revision,target_url)
    WHERE d.target_url=j.content_url AND (
      d.state='pending'
      OR (d.state='retrying' AND COALESCE((d.result->>'retry_after')::timestamptz,d.updated_at)
          >now()-interval '1 hour')
      OR (d.state='failed' AND d.result->>'error_code' IN ('timeout','dns_error',
            'connection_error','tls_error','partial_response','hirify_transport_failure')
          AND d.created_at>=now()-interval '30 days' AND h.source_id IS NOT NULL
          AND COALESCE(r.attempts,0)<3)));
