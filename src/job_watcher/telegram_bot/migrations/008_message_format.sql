ALTER TABLE outbound_parts ADD COLUMN parse_mode text CHECK(parse_mode IN ('HTML'));
