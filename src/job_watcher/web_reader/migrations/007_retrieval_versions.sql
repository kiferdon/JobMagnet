-- Legacy entries cannot substantiate source discovery. Custom v1 may reuse complete content.
ALTER TABLE original_fetch_cache ADD COLUMN extraction_version text;
