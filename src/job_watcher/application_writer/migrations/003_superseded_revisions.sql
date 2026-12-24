ALTER TABLE draft_jobs DROP CONSTRAINT draft_jobs_state_check;
ALTER TABLE draft_jobs ADD CHECK(state IN ('queued','processing','ready','waiting_content','waiting_information','waiting_access','failed','superseded'));
