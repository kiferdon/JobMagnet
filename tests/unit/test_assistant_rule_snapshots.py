import unittest
from uuid import uuid4
from datetime import UTC, datetime

from job_watcher.contracts.assistant import (
    OwnerPreferenceChanged,
    OwnerPreferenceRule,
    PreferenceAction,
)


class RuleSnapshotTests(unittest.TestCase):
    def test_snapshot_rejects_forged_modes_duplicate_ids_and_missing_action(self):
        ident = uuid4()
        preference = PreferenceAction(
            kind="change_preference",
            key="p",
            domain="matching",
            scope="global",
            text="Hard exclusion",
            mode="hard",
        )
        base = dict(
            action_id=ident,
            owner_id="1",
            revision=1,
            preference=preference,
            origin_update_id=1,
            occurred_at=datetime.now(UTC),
        )
        with self.assertRaises(ValueError):
            OwnerPreferenceChanged(
                **base, rules=[OwnerPreferenceRule(action_id=uuid4(), text="Other", mode="hard")]
            )
        with self.assertRaises(ValueError):
            OwnerPreferenceChanged(
                **base,
                rules=[
                    OwnerPreferenceRule(action_id=ident, text="Hard exclusion", mode="presentation")
                ],
            )


class TemplatePreferenceScopeTests(unittest.TestCase):
    def test_cv_rules_scope_to_a_template_and_read_the_retired_family_scope(self):
        rule = dict(
            kind="change_preference",
            key="p",
            domain="cv",
            target="gamedev",
            text="Omit standard versions.",
            mode="presentation",
        )
        self.assertEqual(PreferenceAction(**rule, scope="template").scope, "template")
        self.assertEqual(PreferenceAction(**rule, scope="family").scope, "template")
        with self.assertRaises(ValueError):
            PreferenceAction(**{**rule, "target": "Game Dev"}, scope="template")
