from datetime import UTC, datetime
import json
from unittest.mock import patch

from job_watcher.config_live import LiveConfig
from job_watcher.contracts.company import CompanyLinks
from tests.integration.support import ServiceCase
from tests.live_helpers import live_config_data


class CompanyLinkCacheTests(ServiceCase):
    def test_web_reader_cache_survives_connection_restart_and_failure_keeps_homepage(self):
        from job_watcher.web_reader.company_links import resolve_company_links

        config = LiveConfig.model_validate_json(json.dumps(live_config_data()))
        now = datetime(2026, 10, 27, tzinfo=UTC)
        for index, discovered in enumerate(["https://company.example.test/careers", None]):
            links = CompanyLinks(website_url=f"https://company{index}.example.test/")
            with patch(
                "job_watcher.web_reader.company_links.discover_careers_url", return_value=discovered
            ) as lookup:
                with self.role_connection("web_reader") as conn:
                    first = resolve_company_links(conn, links, config, now=now)
                with self.role_connection("web_reader") as conn:
                    second = resolve_company_links(conn, links, config, now=now)
                lookup.assert_called_once()
                self.assertEqual(first, second)
                self.assertEqual(first.website_url, links.website_url)
                self.assertEqual(first.careers_url, discovered)
