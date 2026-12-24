CREATE TABLE source_inspections (
    address text PRIMARY KEY,
    requested_at timestamptz NOT NULL,
    checked_at timestamptz,
    result jsonb
);
