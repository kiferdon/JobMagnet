CREATE TABLE bot_send_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    next_send_at timestamptz NOT NULL,
    blocked_code text
);
-- A replay starts a new retry budget, while unique tokens preserve every attempt.
ALTER TABLE outbound_attempts DROP CONSTRAINT outbound_attempts_pkey;
ALTER TABLE outbound_attempts ADD PRIMARY KEY(token);
