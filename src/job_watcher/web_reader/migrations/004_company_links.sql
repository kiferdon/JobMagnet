CREATE TABLE company_link_cache (
    website_url text PRIMARY KEY,
    careers_url text,
    checked_at timestamptz NOT NULL
);
