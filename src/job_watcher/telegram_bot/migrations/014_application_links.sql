CREATE TABLE application_link_requests (
    request_id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    vacancy_id uuid NOT NULL,
    vacancy_version bigint NOT NULL,
    canonical_url text NOT NULL,
    payload jsonb NOT NULL,
    result jsonb,
    requested_at timestamptz NOT NULL,
    session_id uuid REFERENCES preparation_sessions(session_id),
    prompt_part_id uuid REFERENCES outbound_parts(part_id)
);
CREATE INDEX application_link_identity ON application_link_requests(owner_id,canonical_url,requested_at);
