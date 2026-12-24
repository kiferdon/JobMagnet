CREATE TABLE runtime_control (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    drain_operation uuid,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO runtime_control(singleton) VALUES(true);
