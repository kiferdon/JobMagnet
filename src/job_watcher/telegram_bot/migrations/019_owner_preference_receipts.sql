CREATE TABLE assistant_preferences (
    action_id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    task_id uuid NOT NULL REFERENCES assistant_tasks(task_id),
    action_key text NOT NULL,
    scope_key text NOT NULL,
    revision bigint NOT NULL,
    payload jsonb NOT NULL,
    desired_active boolean NOT NULL DEFAULT true,
    state text NOT NULL DEFAULT 'pending',
    created_at timestamptz NOT NULL,
    UNIQUE(task_id,action_key)
);
CREATE TABLE assistant_rule_heads (
    owner_id text NOT NULL,
    scope_key text NOT NULL,
    domain text NOT NULL,
    scope text NOT NULL,
    target text,
    revision bigint NOT NULL,
    PRIMARY KEY(owner_id,scope_key)
);
CREATE TABLE assistant_rule_receipts (
    action_id uuid PRIMARY KEY,
    payload jsonb NOT NULL,
    confirmed boolean NOT NULL DEFAULT false
);
ALTER TABLE evaluations DROP CONSTRAINT evaluations_payload_schema_version_check;
ALTER TABLE evaluations ADD CHECK(payload_schema_version IN (1,2,3,4,5,6));

CREATE FUNCTION assistant_rules_current(value jsonb, requested_owner text) RETURNS boolean
LANGUAGE sql STABLE AS $$
SELECT NOT EXISTS (
    SELECT 1 FROM assistant_rule_heads h
    WHERE h.owner_id=requested_owner AND h.domain='matching'
      AND (h.scope='global' OR EXISTS (
        SELECT 1 FROM jsonb_array_elements(COALESCE(value->'profile_results','[]'::jsonb)) r
        WHERE r->>'profile_id'=h.target))
      AND COALESCE((value->'preference_revisions'->>h.scope_key)::bigint,0)<h.revision
);
$$;
