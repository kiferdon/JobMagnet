import json
import unittest
from unittest.mock import patch
import time

from tests.live_helpers import live_publication_data
from tests.unit.test_hirify_normalization import vacancy


def slow_company_lookup(url, timeout):
    time.sleep(10)
    return "<html></html>"


def successful_company_lookup(url, timeout):
    return '<a href="/careers">Careers</a>'


class CompanyLinkTests(unittest.TestCase):
    def test_bounded_worker_returns_successful_html(self):
        from job_watcher.web_reader.company_links import fetch_public_html

        self.assertEqual(
            fetch_public_html(
                "https://company.example.test/", timeout=2, _worker=successful_company_lookup
            ),
            '<a href="/careers">Careers</a>',
        )

    def test_absolute_discovery_deadline_covers_a_stalled_dns_or_http_worker(self):
        from job_watcher.web_reader.company_links import fetch_public_html

        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            fetch_public_html(
                "https://company.example.test/", timeout=0.15, _worker=slow_company_lookup
            )
        self.assertLess(time.monotonic() - started, 1.5)

    def test_careers_discovery_prefers_own_navigation_and_rejects_ambiguous_links(self):
        from job_watcher.web_reader.company_links import discover_careers_url

        body = (
            '<a href="https://other.example.test/jobs">Careers at our partner</a>'
            '<a href="/careers">Careers</a>'
        )
        self.assertEqual(
            discover_careers_url("https://company.example.test/", fetch=lambda *a, **kw: body),
            "https://company.example.test/careers",
        )
        self.assertIsNone(
            discover_careers_url(
                "https://company.example.test/",
                fetch=lambda *a, **kw: '<a href="/careers">Careers</a><a href="/jobs">Jobs</a>',
            )
        )

    def test_verified_directory_overrides_older_description_links_during_normalization(self):
        from job_watcher.config_live import LiveConfig
        from job_watcher.web_reader.company_links import enrich_company_links
        from job_watcher.web_reader.hirify_normalization import normalize_vacancy
        from tests.live_helpers import live_config_data

        config = LiveConfig.model_validate_json(
            json.dumps(
                live_config_data(
                    company_links={
                        "Synthetic Systems": {
                            "website_url": "https://approved.example.test/",
                            "careers_url": "https://approved.example.test/careers",
                        },
                    }
                )
            )
        )
        data = vacancy(
            company_website="https://old.example.test/",
            description="[Company website](https://old.example.test/)\n[Careers](https://old.example.test/careers)",
        )
        enriched = enrich_company_links(None, data, config)
        _, text = normalize_vacancy(enriched)
        self.assertIn("Company website: https://approved.example.test/", text)
        self.assertIn("Company careers: https://approved.example.test/careers", text)
        from job_watcher.contracts.live import PublicationV2
        from job_watcher.domain.extraction import extract_facts

        data["description"] = (
            "About the company\n\nWebsite: https://old.example.test/\n\nCareers: https://old.example.test/careers"
        )
        _, text = normalize_vacancy(enrich_company_links(None, data, config))
        facts = extract_facts(
            PublicationV2.model_validate_json(json.dumps(live_publication_data(text=text))), {}
        )
        self.assertEqual(facts.company_website_url, "https://approved.example.test/")
        self.assertEqual(facts.company_careers_url, "https://approved.example.test/careers")

    def test_careers_result_and_failed_lookup_are_cached_durably(self):
        from datetime import UTC, datetime
        from job_watcher.contracts.company import CompanyLinks
        from job_watcher.config_live import LiveConfig
        from job_watcher.web_reader.company_links import resolve_company_links
        from tests.live_helpers import live_config_data

        config = LiveConfig.model_validate_json(json.dumps(live_config_data()))
        now = datetime(2026, 10, 27, tzinfo=UTC)

        class Cache:
            row = None

            def execute(self, sql, params):
                if sql.startswith("INSERT"):
                    self.row = (params[1], params[2])
                return self

            def fetchone(self):
                return self.row

        for discovered in ["https://company.example.test/careers", None]:
            cache = Cache()
            with patch(
                "job_watcher.web_reader.company_links.discover_careers_url", return_value=discovered
            ) as lookup:
                for _ in range(2):
                    result = resolve_company_links(
                        cache,
                        CompanyLinks(website_url="https://company.example.test/"),
                        config,
                        now=now,
                    )
                    self.assertEqual(result.careers_url, discovered)
                    self.assertEqual(result.website_url, "https://company.example.test/")
                lookup.assert_called_once()

    def test_source_links_and_geography_survive_normalization_and_extraction(self):
        from job_watcher.contracts.live import PublicationV2
        from job_watcher.domain.extraction import extract_facts
        from job_watcher.web_reader.hirify_normalization import normalize_vacancy

        _, text = normalize_vacancy(
            vacancy(
                company_website_url="https://company.example.test/",
                company_careers_url="https://company.example.test/careers",
                regions=["Europe"],
            )
        )
        facts = extract_facts(
            PublicationV2.model_validate_json(json.dumps(live_publication_data(text=text))), {}
        )
        self.assertEqual(facts.company_website_url, "https://company.example.test/")
        self.assertEqual(facts.company_careers_url, "https://company.example.test/careers")
        self.assertEqual(facts.hiring_locations, ["Europe"])
        self.assertIsNone(facts.hiring_countries)

    def test_company_links_are_extracted_from_labelled_html_and_markdown(self):
        from job_watcher.web_reader.company_links import source_company_links

        for description, format in [
            (
                '<a href="https://company.example.test/">Company website</a>'
                '<a href="https://jobs.example.test/company">Careers</a>',
                "html",
            ),
            (
                "[Company website](https://company.example.test/)\n"
                "[Careers](https://jobs.example.test/company)",
                "markdown",
            ),
        ]:
            with self.subTest(format=format):
                links = source_company_links(
                    vacancy(
                        description=description,
                        description_format=format,
                    )
                )
                self.assertEqual(links.website_url, "https://company.example.test/")
                self.assertEqual(links.careers_url, "https://jobs.example.test/company")

    def test_masked_company_and_ambiguous_or_unsafe_links_are_not_guessed(self):
        from job_watcher.web_reader.company_links import source_company_links

        self.assertIsNone(
            source_company_links(
                vacancy(
                    company_masked=True,
                    company_website_url="https://company.example.test/",
                )
            ).website_url
        )
        for url in [
            "javascript:alert(1)",
            "https://user:secret@example.test/",
            "http://127.0.0.1/",
            "https://example.test/\nforged",
            "https://localhost/",
        ]:
            with self.subTest(url=url):
                self.assertIsNone(
                    source_company_links(vacancy(company_website_url=url)).website_url
                )
        links = source_company_links(
            vacancy(
                description=(
                    "[Company website](https://one.example.test/)\n"
                    "[Company website](https://two.example.test/)"
                )
            )
        )
        self.assertIsNone(links.website_url)

    def test_careers_discovery_follows_only_an_explicit_link_and_falls_back_on_failure(self):
        from job_watcher.web_reader.company_links import discover_careers_url

        self.assertEqual(
            discover_careers_url(
                "https://company.example.test/",
                fetch=lambda url, timeout: '<a href="/careers">Join us</a>',
            ),
            "https://company.example.test/careers",
        )
        self.assertIsNone(
            discover_careers_url(
                "https://company.example.test/",
                fetch=lambda url, timeout: '<a href="/news">News</a>',
            )
        )
        self.assertIsNone(
            discover_careers_url(
                "https://company.example.test/",
                fetch=lambda url, timeout: (_ for _ in ()).throw(TimeoutError()),
            )
        )

    def test_private_dns_answers_are_rejected_before_connecting(self):
        from job_watcher.web_reader.company_links import _fetch_public_html

        with (
            patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]),
            patch("socket.create_connection") as connect,
        ):
            with self.assertRaises(ValueError):
                _fetch_public_html("https://company.example.test/", timeout=1)
            connect.assert_not_called()

    def test_verified_company_directory_is_validated_and_case_insensitive(self):
        from job_watcher.config_live import LiveConfig
        from tests.live_helpers import live_config_data
        from job_watcher.web_reader.company_links import configured_company_links

        config = LiveConfig.model_validate_json(
            json.dumps(
                live_config_data(
                    company_links={
                        "Synthetic Systems": {"website_url": "https://company.example.test/"},
                    }
                )
            )
        )
        self.assertEqual(
            configured_company_links(config, "SYNTHETIC SYSTEMS").website_url,
            "https://company.example.test/",
        )
        with self.assertRaises(ValueError):
            LiveConfig.model_validate_json(
                json.dumps(
                    live_config_data(
                        company_links={
                            "Synthetic Systems": {"website_url": "javascript:alert(1)"},
                        }
                    )
                )
            )

    def test_labelled_website_links_have_evidence_and_conflicts_remain_unknown(self):
        from job_watcher.contracts.live import PublicationV2
        from job_watcher.domain.extraction import extract_facts

        text = (
            "Company website: https://one.example.test/\nCompany website: https://two.example.test/"
        )
        facts = extract_facts(
            PublicationV2.model_validate_json(json.dumps(live_publication_data(text=text))), {}
        )
        self.assertIsNone(facts.company_website_url)
