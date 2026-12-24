CREATE TABLE reader_cooldown (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    retry_at timestamptz NOT NULL,
    wait_seconds integer NOT NULL CHECK (wait_seconds >= 0),
    premium boolean NOT NULL
);

CREATE TABLE reader_scan_health (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    monitoring_since timestamptz NOT NULL,
    incident_started_at timestamptz
);

CREATE TABLE daily_health_check (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    checked_on date,
    checked_at timestamptz,
    CHECK ((checked_on IS NULL) = (checked_at IS NULL))
);
