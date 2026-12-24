ALTER TABLE original_fetch_results ADD COLUMN progress_published_at timestamptz,
    ADD COLUMN progress_retry_at timestamptz;
