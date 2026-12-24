CREATE TABLE feedback_interpretations (
    feedback_id uuid PRIMARY KEY REFERENCES vacancy_feedback(feedback_id),
    revision bigint NOT NULL,
    payload jsonb NOT NULL
);
CREATE TABLE feedback_learning_prompts (
    part_id uuid PRIMARY KEY REFERENCES outbound_parts(part_id),
    feedback_id uuid NOT NULL REFERENCES vacancy_feedback(feedback_id),
    revision bigint NOT NULL
);
