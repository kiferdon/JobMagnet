ALTER TABLE evaluations DROP CONSTRAINT evaluations_payload_schema_version_check;
ALTER TABLE evaluations ADD CONSTRAINT evaluations_payload_schema_version_check
    CHECK(payload_schema_version IN (1,2,3,4,5));
