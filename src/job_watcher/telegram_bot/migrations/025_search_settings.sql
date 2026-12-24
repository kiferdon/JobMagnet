-- Owner search settings edited from the bot: profile activity and weights, and
-- acceptable work locations. One current snapshot per owner; every change bumps
-- the revision and publishes the full snapshot to the matcher.
CREATE TABLE owner_search_settings (
    owner_id text PRIMARY KEY,
    revision bigint NOT NULL CHECK(revision>0),
    payload jsonb NOT NULL CHECK(jsonb_typeof(payload)='object'),
    updated_at timestamptz NOT NULL
);
