-- The owner's latest search settings received from the bot. Older revisions
-- never replace a newer one; settings rank and filter, they never rescore.
CREATE TABLE owner_search_settings (
    owner_id text PRIMARY KEY,
    revision bigint NOT NULL CHECK(revision>0),
    payload jsonb NOT NULL CHECK(jsonb_typeof(payload)='object'),
    received_at timestamptz NOT NULL
);
