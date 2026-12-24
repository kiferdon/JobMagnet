CREATE TABLE vacancy_identity_aliases (
    canonical_key text PRIMARY KEY,
    vacancy_id uuid NOT NULL REFERENCES vacancies(vacancy_id)
);
INSERT INTO vacancy_identity_aliases SELECT canonical_key,vacancy_id FROM vacancies;
