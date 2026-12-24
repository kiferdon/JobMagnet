import unittest
from pydantic import ValidationError
from job_watcher.contracts.assistant import AssistantPlan
from job_watcher.contracts import content


class CustomPreparationTests(unittest.TestCase):
    def test_action_accepts_public_url(self):
        plan = AssistantPlan(
            actions=[
                dict(
                    kind="prepare_custom_job", key="cv", url="https://careers.example.test/jobs/42"
                )
            ]
        )
        self.assertEqual(plan.actions[0].kind, "prepare_custom_job")

    def test_private_url_rejected(self):
        with self.assertRaises(ValidationError):
            AssistantPlan(
                actions=[dict(kind="prepare_custom_job", key="cv", url="http://127.0.0.1/job")]
            )

    def test_custom_contract_has_owner_not_publication(self):
        from uuid import uuid4

        request = content.CustomDescriptionRequest(
            request_id=uuid4(), owner_id="owner", target_url="https://example.com/job"
        )
        self.assertNotIn("publication", request.model_dump())
