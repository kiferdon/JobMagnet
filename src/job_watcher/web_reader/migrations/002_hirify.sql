CREATE TABLE hirify_cache (
    vacancy_id bigint PRIMARY KEY CHECK(vacancy_id>0),
    fetched_at timestamptz NOT NULL,
    payload jsonb NOT NULL
);
CREATE TABLE hirify_api_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    next_request_at timestamptz,
    blocked_code text,
    last_error_code text,
    last_account_check_at timestamptz,
    account jsonb NOT NULL DEFAULT '{}'::jsonb,
    notice jsonb
);
INSERT INTO hirify_api_state(singleton) VALUES(true);
