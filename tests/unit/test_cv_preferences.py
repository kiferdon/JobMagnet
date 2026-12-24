"""Presentation rules are pinned with each CV and never become candidate facts."""

import json
from pathlib import Path
import tempfile
import unittest

from tests.unit.test_tailoring import make_claim, tailored_answer


class CVPreferenceTests(unittest.TestCase):
    def test_writer_and_reviewer_receive_same_preferences_without_changing_facts(self):
        from job_watcher.application_writer.tailoring import build_tailoring_prompt
        from job_watcher.application_writer.review import build_review_prompt, review_fingerprint

        with tempfile.TemporaryDirectory() as directory:
            claim = make_claim(Path(directory))
            snapshot = {
                "revisions": {"cv:template:gamedev": 1},
                "rules": [
                    {
                        "id": "synthetic",
                        "scope": "template",
                        "text": "Show C++ once in languages; omit standard versions.",
                    }
                ],
            }
            changed = claim.model_copy(update={"preferences": snapshot})
            writer = json.loads(build_tailoring_prompt(changed).split("\n", 1)[1])
            reviewer = json.loads(build_review_prompt(changed, tailored_answer()).split("\n", 1)[1])
            self.assertEqual(writer["preferences"], snapshot)
            self.assertEqual(reviewer["preferences"], snapshot)
            self.assertEqual(
                writer["facts"],
                json.loads(build_tailoring_prompt(claim).split("\n", 1)[1])["facts"],
            )
            self.assertNotEqual(
                review_fingerprint(claim, tailored_answer()),
                review_fingerprint(changed, tailored_answer()),
            )

    def test_request_v3_preserves_old_request_parsing(self):
        from job_watcher.contracts.applications import parse_draft_request, DraftRequestV3

        with tempfile.TemporaryDirectory() as directory:
            old = make_claim(Path(directory)).request
            newer = DraftRequestV3(**old.model_dump(), refresh_preferences=True)
            self.assertTrue(parse_draft_request(newer.model_dump(mode="json")).refresh_preferences)
            self.assertEqual(type(parse_draft_request(old.model_dump(mode="json"))), type(old))
