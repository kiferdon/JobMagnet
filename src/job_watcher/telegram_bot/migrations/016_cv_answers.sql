CREATE TABLE cv_question_prompts (
    part_id uuid PRIMARY KEY REFERENCES outbound_parts(part_id),
    question_job_id uuid NOT NULL REFERENCES preparation_jobs(job_id),
    questions jsonb NOT NULL
);
