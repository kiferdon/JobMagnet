import unittest

from job_watcher.domain.identity import canonical_key, normalize_job_url
from tests.helpers import make_publication


class IdentityTests(unittest.TestCase):
    def test_namespaced_job_ids_link_sources_but_not_employers(self):
        first = make_publication()
        other = first.model_copy(update={"source_id": "sample-web"})
        self.assertEqual(canonical_key(first), canonical_key(other))
        self.assertNotEqual(
            canonical_key(first),
            canonical_key(other.model_copy(update={"ats_namespace": "another/employer"})),
        )

    def test_meaningful_url_queries_keep_jobs_distinct(self):
        self.assertEqual(
            normalize_job_url(
                "https://CAREERS.example.test/Role?job=1&utm_source=li&trackingId=x#apply"
            ),
            "https://careers.example.test/Role?job=1",
        )
        self.assertNotEqual(
            normalize_job_url("https://example.test/?job=1"),
            normalize_job_url("https://example.test/?job=2"),
        )
        self.assertNotEqual(
            normalize_job_url("https://example.test/A%2FB"),
            normalize_job_url("https://example.test/A/B"),
        )

    def test_equal_titles_without_common_identity_remain_separate(self):
        first = make_publication(ats_namespace=None, employer_job_id=None, source_url=None)
        second = first.model_copy(update={"external_id": "other-job"})
        self.assertNotEqual(canonical_key(first), canonical_key(second))
