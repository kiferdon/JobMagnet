CREATE TABLE match_feedback (
    feedback_id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    vacancy_id uuid NOT NULL,
    vacancy_version bigint NOT NULL,
    profile_id text NOT NULL,
    profile_version bigint NOT NULL,
    payload jsonb NOT NULL,
    evaluation jsonb NOT NULL,
    UNIQUE(owner_id,vacancy_id,vacancy_version,profile_id,profile_version)
);
CREATE TABLE manual_applications (
    owner_id text NOT NULL,
    vacancy_id uuid NOT NULL,
    job_id uuid REFERENCES preparation_jobs(job_id),
    applied boolean NOT NULL,
    applied_at timestamptz,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY(owner_id,vacancy_id)
);
CREATE TABLE application_assertions (
    assertion_id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    vacancy_id uuid NOT NULL,
    job_id uuid,
    applied boolean NOT NULL,
    recorded_at timestamptz NOT NULL
);
ALTER TABLE preparation_prompts ADD COLUMN feedback_id uuid REFERENCES match_feedback(feedback_id);
