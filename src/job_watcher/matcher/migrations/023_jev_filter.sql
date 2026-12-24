-- Jev pre-filter: a decision holds for one Codex job (its text, profiles and owner
-- rules), so the same text under changed profiles is judged again. In filter mode
-- the strict decision gates Codex; shadow rows keep their meaning.
ALTER TABLE jev_shadow DROP CONSTRAINT jev_shadow_vacancy_id_text_sha256_key;
CREATE INDEX jev_shadow_vacancy ON jev_shadow(vacancy_id, text_sha256);
