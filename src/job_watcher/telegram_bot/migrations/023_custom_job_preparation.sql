CREATE TABLE custom_job_requests (
    request_id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    task_id uuid NOT NULL,
    action_key text NOT NULL,
    target_url text NOT NULL,
    state text NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','complete','failed','cancelled')),
    result jsonb,
    created_at timestamptz NOT NULL,
    UNIQUE(task_id, action_key),
    FOREIGN KEY(task_id, action_key) REFERENCES assistant_actions(task_id, action_key)
);
