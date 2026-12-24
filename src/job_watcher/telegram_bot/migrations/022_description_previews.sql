ALTER TABLE evaluations DROP CONSTRAINT evaluations_payload_schema_version_check;
ALTER TABLE evaluations ADD CHECK(payload_schema_version IN (1,2,3,4,5,6,7,8));
