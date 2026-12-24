"""Owner requests select saved job cards without inventing targets."""

import json
import unittest
from uuid import uuid4

from pydantic import ValidationError

from job_watcher.contracts.assistant import AssistantPlan


class AssistantJobCardContractTests(unittest.TestCase):
    def plan(self, **target):
        return AssistantPlan.model_validate_json(
            json.dumps({"actions": [{"kind": "send_job_card", "key": "card", **target}]})
        )

    def test_card_can_target_an_exact_saved_job_or_a_unique_lookup(self):
        for target in [
            {"vacancy_id": str(uuid4()), "vacancy_version": 2},
            {"url": "https://hirify.me/jobs/42-engineer"},
            {"query": "Example Company"},
        ]:
            with self.subTest(target=target):
                try:
                    action = self.plan(**target).actions[0]
                except ValidationError as error:
                    self.fail(
                        f"Owner job-card requests are unsupported: {error.error_count()} errors"
                    )
                self.assertEqual(action.kind, "send_job_card")

    def test_ambiguous_or_unsafe_target_shapes_are_rejected(self):
        for target in [
            {},
            {"query": " "},
            {"vacancy_version": 1},
            {"vacancy_id": str(uuid4()), "query": "Other job"},
            {"vacancy_id": str(uuid4()), "vacancy_version": 0},
            {"url": "file:///etc/passwd"},
            {"url": "https://user:password@example.test/job"},
        ]:
            with self.subTest(target=target), self.assertRaises(ValidationError):
                self.plan(**target)
