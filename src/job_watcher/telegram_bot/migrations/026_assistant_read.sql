-- Saved read rounds of an assistant task, so a restart resumes without
-- repeating model calls.
ALTER TABLE assistant_tasks ADD COLUMN observations jsonb NOT NULL DEFAULT '[]'::jsonb
    CHECK (jsonb_typeof(observations)='array');

-- Read-only views for owner `/do` questions; only telegram_bot_assistant
-- (granted by bootstrap) may select them.
CREATE VIEW assistant_deliveries WITH (security_barrier) AS
SELECT d.vacancy_id, d.vacancy_version, 'alert'::text AS kind, d.committed_at AS queued_at,
    (SELECT max(p.sent_at) FROM outbound_parts p WHERE p.delivery_id=d.delivery_id AND p.state='sent') AS sent_at,
    NULL::uuid AS digest_run_id
FROM deliveries d
UNION ALL
SELECT m.vacancy_id, m.vacancy_version, 'digest'::text, r.created_at,
    (SELECT max(p.sent_at) FROM outbound_parts p WHERE p.digest_run_id=r.run_id AND p.state='sent'),
    r.run_id
FROM digest_members m JOIN digest_runs r USING(run_id);

COMMENT ON VIEW assistant_deliveries IS
    'Vacancies delivered automatically: kind alert (instant notification) or digest (member of a planned digest). sent_at is null until Telegram confirmed the message.';

CREATE VIEW assistant_digests WITH (security_barrier) AS
SELECT r.run_id AS digest_run_id, r.scheduled_at, r.created_at, r.state, r.schedule_version,
    (SELECT count(*) FROM digest_members m WHERE m.run_id=r.run_id) AS members,
    (SELECT max(p.sent_at) FROM outbound_parts p WHERE p.digest_run_id=r.run_id AND p.state='sent') AS sent_at
FROM digest_runs r;

COMMENT ON VIEW assistant_digests IS 'Planned digests: state ready, sent or superseded; members is the vacancy count';

CREATE VIEW assistant_feedback WITH (security_barrier) AS
SELECT vacancy_id, vacancy_version, 'match'::text AS kind, payload->>'profile_id' AS profile_id,
    payload->>'reason' AS reason, (payload->>'withdrawn')::boolean AS withdrawn,
    (payload->>'recorded_at')::timestamptz AS recorded_at
FROM match_feedback
UNION ALL
SELECT vacancy_id, vacancy_version, 'text', NULL, NULL, (payload->>'withdrawn')::boolean,
    (payload->>'recorded_at')::timestamptz
FROM vacancy_feedback;

COMMENT ON VIEW assistant_feedback IS
    'Owner feedback on vacancies: kind match (wrong match, reason specialization/location/seniority/evidence/other) or text (free text, not exposed)';

CREATE VIEW assistant_preparations WITH (security_barrier) AS
SELECT s.session_id, s.vacancy_id, s.vacancy_version, s.template_id, s.language,
    s.generation_state, s.revision, s.created_at
FROM preparation_sessions s;

COMMENT ON VIEW assistant_preparations IS
    'CV preparation sessions opened from job cards; generation_state shows whether a CV was generated';
