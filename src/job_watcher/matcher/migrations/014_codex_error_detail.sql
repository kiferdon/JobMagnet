-- Why the last model result for a job was rejected: a fixed slug, never model or vacancy text.
ALTER TABLE codex_jobs ADD COLUMN last_error_detail text
    CHECK(last_error_detail IS NULL OR last_error_detail ~ '^[a-z][a-z0-9_]{0,99}$');
