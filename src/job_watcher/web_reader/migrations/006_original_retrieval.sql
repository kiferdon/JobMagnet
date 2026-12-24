CREATE TABLE original_fetch_cache (
    url text PRIMARY KEY,
    final_url text NOT NULL,
    result jsonb NOT NULL,
    fetched_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE TABLE original_fetch_results (
    request_id uuid PRIMARY KEY,
    request_hash text NOT NULL,
    result jsonb NOT NULL,
    completed_at timestamptz NOT NULL
);
CREATE TABLE original_host_state (
    host text PRIMARY KEY,
    next_request_at timestamptz NOT NULL,
    last_error_code text,
    http_status integer
);
