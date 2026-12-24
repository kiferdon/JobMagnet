CREATE TABLE owner_preference_heads (
    owner_id text NOT NULL,
    scope_key text NOT NULL,
    revision bigint NOT NULL CHECK(revision>0),
    payload jsonb NOT NULL,
    PRIMARY KEY(owner_id,scope_key)
);
CREATE TABLE owner_preference_actions (
    action_id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    payload jsonb NOT NULL
);
CREATE TABLE owner_preference_recheck (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    after_id uuid,
    pending boolean NOT NULL DEFAULT false
);
INSERT INTO owner_preference_recheck(singleton) VALUES(true);
