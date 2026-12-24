import json
from pathlib import Path
import unittest

from job_watcher.config_live import LiveConfig, LiveSource
from tests.live_helpers import live_config_data


class SourceCatalogTests(unittest.TestCase):
    def test_all_requested_sources_are_distinct_and_require_review_before_activation(self):
        path = Path(__file__).resolve().parents[2] / "tests/fixtures/telegram_sources.json"
        catalog = json.loads(path.read_bytes())
        sources = [LiveSource.model_validate(x) for x in catalog["sources"]]
        self.assertEqual(len(sources), 18)
        self.assertEqual(len({s.id for s in sources}), 18)
        addresses = {s.address.casefold() for s in sources}
        self.assertEqual(len(addresses), 18)
        self.assertTrue({"@gamedevjobs", "@gamedevjob", "@g_jobbot"} <= addresses)
        self.assertTrue(
            all(not s.enabled and not s.collection_reviewed and s.peer_id is None for s in sources)
        )
        LiveConfig.model_validate(live_config_data(sources=catalog["sources"]))
        self.assertEqual(catalog["source_groups"]["allgigs"], ["freelance"])
