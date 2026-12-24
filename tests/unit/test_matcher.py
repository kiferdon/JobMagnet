import unittest
from uuid import uuid4

from job_watcher.matcher.processor import build_evaluation
from job_watcher.matcher.repository import assert_profile_unchanged, profile_fingerprint
from tests.helpers import make_profile, make_publication


class MatcherTests(unittest.TestCase):
    def test_profile_version_reuse_rejects_changed_criteria(self):
        profile = make_profile()
        changed = make_profile(unknown_policy="reject")
        with self.assertRaises(ValueError):
            assert_profile_unchanged(profile_fingerprint(profile), changed)
        assert_profile_unchanged(profile_fingerprint(profile), make_profile())

    def test_evaluation_batches_independent_profiles_and_provenance(self):
        opposite = make_profile(
            id="onsite",
            name="Onsite",
            required=[{"field": "work_arrangement", "operator": "equals", "operand": "on_site"}],
        )
        result = build_evaluation(uuid4(), 1, [make_publication()], [make_profile(), opposite])
        self.assertEqual([item.category for item in result.profile_results], ["strong", "rejected"])
        self.assertEqual(result.provenance["skills"], ["sample-channel/post-1"])
        self.assertEqual(result.application_url, "https://careers.example.test/jobs/42")

    def test_conflicts_remain_unknown_for_each_profile(self):
        conflicting = make_publication(source_id="second", facts={"skills": ["Python"]})
        result = build_evaluation(uuid4(), 2, [make_publication(), conflicting], [make_profile()])
        self.assertIsNone(result.facts.skills)
        self.assertEqual(result.profile_results[0].category, "potential")
