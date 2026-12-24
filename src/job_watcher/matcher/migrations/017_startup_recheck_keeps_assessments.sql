-- A recheck either refreshes policy (an owner matching rule changed) or only
-- reconciles work (matcher startup). Reconciliation keeps existing assessments
-- whose content is unchanged, so a profile or rule change never rescores them.
ALTER TABLE owner_preference_recheck
    ADD COLUMN refresh_policy boolean NOT NULL DEFAULT true;
