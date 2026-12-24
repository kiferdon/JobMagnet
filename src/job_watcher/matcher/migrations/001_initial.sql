CREATE TABLE vacancies (
    vacancy_id uuid PRIMARY KEY,
    canonical_key text NOT NULL UNIQUE,
    current_version bigint NOT NULL DEFAULT 0 CHECK (current_version >= 0),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE observations (
    source_id text NOT NULL,
    external_id text NOT NULL,
    source_revision bigint NOT NULL CHECK (source_revision > 0),
    vacancy_id uuid NOT NULL REFERENCES vacancies (vacancy_id),
    content_hash text NOT NULL,
    payload jsonb NOT NULL,
    PRIMARY KEY (source_id, external_id, source_revision)
);
CREATE TABLE observation_heads (
    source_id text NOT NULL,
    external_id text NOT NULL,
    source_revision bigint NOT NULL,
    PRIMARY KEY (source_id, external_id),
    FOREIGN KEY (source_id, external_id, source_revision)
        REFERENCES observations (source_id, external_id, source_revision)
);
CREATE TABLE vacancy_versions (
    vacancy_id uuid NOT NULL REFERENCES vacancies (vacancy_id),
    vacancy_version bigint NOT NULL CHECK (vacancy_version > 0),
    facts jsonb NOT NULL,
    provenance jsonb NOT NULL,
    application_url text,
    PRIMARY KEY (vacancy_id, vacancy_version)
);
CREATE TABLE profile_versions (
    profile_id text NOT NULL,
    profile_version integer NOT NULL CHECK (profile_version > 0),
    fingerprint text NOT NULL,
    profile jsonb NOT NULL,
    PRIMARY KEY (profile_id, profile_version)
);
CREATE TABLE results (
    vacancy_id uuid NOT NULL,
    vacancy_version bigint NOT NULL,
    profile_id text NOT NULL,
    profile_version integer NOT NULL,
    evaluator_version text NOT NULL,
    result jsonb NOT NULL,
    PRIMARY KEY (vacancy_id, vacancy_version, profile_id, profile_version, evaluator_version),
    FOREIGN KEY (vacancy_id, vacancy_version)
        REFERENCES vacancy_versions (vacancy_id, vacancy_version),
    FOREIGN KEY (profile_id, profile_version)
        REFERENCES profile_versions (profile_id, profile_version)
);
