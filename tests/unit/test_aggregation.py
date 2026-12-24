import unittest

from job_watcher.domain.aggregation import aggregate_facts
from tests.helpers import make_publication


class AggregationTests(unittest.TestCase):
    def test_known_conflicts_become_unknown_with_provenance(self):
        first = make_publication()
        second = first.model_copy(
            update={
                "source_id": "sample-web",
                "facts": first.facts.model_copy(update={"work_arrangement": "on_site"}),
            }
        )
        result = aggregate_facts([first, second])
        self.assertIsNone(result.facts.work_arrangement)
        self.assertIn("work_arrangement", result.conflicts)
        self.assertEqual(
            result.provenance["work_arrangement"], ["sample-channel/post-1", "sample-web/post-1"]
        )
        self.assertEqual(result, aggregate_facts([second, first]))

    def test_missing_observations_do_not_erase_known_facts(self):
        first = make_publication()
        second = make_publication(source_id="sample-web", facts={})
        self.assertEqual(aggregate_facts([first, second]).facts.skills, ["c++"])

    def test_set_order_and_case_do_not_create_conflicting_facts(self):
        first = make_publication(facts={"skills": ["C++", "Linux"]})
        second = make_publication(source_id="sample-web", facts={"skills": ["linux", "c++"]})
        result = aggregate_facts([first, second])
        self.assertNotIn("skills", result.conflicts)
        self.assertEqual(result.facts.skills, ["c++", "linux"])

    def test_known_unequal_sets_conflict_as_whole_fields(self):
        first = make_publication(facts={"skills": ["C++"]})
        second = make_publication(source_id="sample-web", facts={"skills": []})
        self.assertIsNone(aggregate_facts([first, second]).facts.skills)
