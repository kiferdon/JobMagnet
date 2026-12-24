ALTER TABLE health_reports DROP CONSTRAINT health_reports_trigger_check;
ALTER TABLE health_reports ADD CONSTRAINT health_reports_trigger_check
    CHECK (trigger IN ('scheduled','manual','incident'));

CREATE TABLE reader_incident_notice_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    last_event_at timestamptz NOT NULL
);

CREATE TABLE daily_health_check (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    checked_on date,
    checked_at timestamptz,
    CHECK ((checked_on IS NULL) = (checked_at IS NULL))
);
