"""Offline behavioral checks using synthetic HTML and mocked transport."""

import importlib.util
import io
from pathlib import Path
from contextlib import redirect_stdout
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "probe_linkedin.py"
SPEC = importlib.util.spec_from_file_location("probe_linkedin", SCRIPT)
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)


class LinkedInProbeTests(unittest.TestCase):
    def test_post_extracts_career_and_short_links_without_profiles(self):
        result = probe.inspect_page(
            '<title>Hiring</title><a href="https://careers.example.test/jobs/42">Apply</a>'
            '<a href="https://lnkd.in/example">Apply</a><a href="/in/example">Author</a>',
            "https://www.linkedin.com/posts/example-hiring",
        )
        self.assertEqual(result["outcome"], "candidate_links_found")
        self.assertEqual(
            result["outbound_urls"],
            ["https://careers.example.test/jobs/42", "https://lnkd.in/example"],
        )
        self.assertEqual(result["post_urls"], [])

    def test_redirect_wrapper_exposes_target_without_following_it(self):
        result = probe.inspect_page(
            '<a href="/redir/redirect?url=https%3A%2F%2Fcareers.example.test%2F42">Apply</a>',
            "https://www.linkedin.com/posts/example-hiring",
        )
        self.assertEqual(result["outbound_urls"], ["https://careers.example.test/42"])

    def test_job_links_are_deduplicated_without_tracking_queries(self):
        result = probe.inspect_page(
            '<a href="/jobs/view/example-42?trackingId=a">Job</a>'
            '<a href="/jobs/view/example-42?trackingId=b">Job</a>',
            "https://www.linkedin.com/jobs/search/",
        )
        self.assertEqual(result["job_urls"], ["https://www.linkedin.com/jobs/view/example-42"])

    def test_inline_sign_in_prompt_does_not_hide_public_job_links(self):
        result = probe.inspect_page(
            '<title>C++ jobs</title>Sign in <a href="/jobs/view/example-42">Job</a>',
            "https://www.linkedin.com/jobs/search/",
        )
        self.assertEqual(result["outcome"], "candidate_links_found")

    def test_error_pages_are_never_empty_successes(self):
        for status, outcome in (
            (429, "rate_limited"),
            (403, "access_denied"),
            (999, "access_denied"),
            (503, "http_error"),
        ):
            with self.subTest(status=status):
                self.assertEqual(
                    probe.inspect_page("", "https://www.linkedin.com/jobs/search/", status)[
                        "outcome"
                    ],
                    outcome,
                )

    def test_authwall_and_challenge_are_reported(self):
        for title, path, expected in (
            ("Sign in | LinkedIn", "/jobs/search/", "authentication_required"),
            ("Welcome", "/authwall", "authentication_required"),
            ("Security verification", "/posts/example", "challenge"),
        ):
            with self.subTest(title=title):
                self.assertEqual(
                    probe.inspect_page(
                        f"<title>{title}</title>", "https://www.linkedin.com" + path
                    )["outcome"],
                    expected,
                )

    def test_unknown_markup_does_not_mean_zero_vacancies(self):
        self.assertEqual(
            probe.inspect_page("<p>Different layout</p>", "https://www.linkedin.com/jobs/search/")[
                "outcome"
            ],
            "unrecognized",
        )

    def test_non_public_routes_and_other_hosts_are_rejected(self):
        for url in (
            "http://www.linkedin.com/jobs/search/",
            "https://linkedin.com.example.test/posts/x",
            "https://www.linkedin.com/in/example",
            "https://user@www.linkedin.com/posts/x",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                probe.validate_url(url)

    def test_network_failure_is_reported_without_retries(self):
        opener = Mock()
        opener.open.side_effect = URLError("no network")
        with patch.object(probe, "build_opener", return_value=opener):
            self.assertEqual(
                probe.probe("https://www.linkedin.com/jobs/search/")["outcome"],
                "network_or_decode_error",
            )
        opener.open.assert_called_once()

    def test_redirect_is_not_automatically_followed(self):
        opener = Mock()
        opener.open.side_effect = HTTPError(
            "https://www.linkedin.com/jobs/search/",
            302,
            "Found",
            {"Location": "/login"},
            io.BytesIO(),
        )
        with patch.object(probe, "build_opener", return_value=opener):
            self.assertEqual(
                probe.probe("https://www.linkedin.com/jobs/search/")["outcome"], "redirect"
            )
        opener.open.assert_called_once()

    def test_redirect_handler_does_not_create_a_followup_request(self):
        self.assertIsNone(
            probe.NoRedirects().redirect_request(
                None, None, 302, "Found", {}, "https://www.linkedin.com/login"
            )
        )

    def test_cli_stops_after_rate_limit_without_probing_next_url(self):
        with (
            patch("sys.argv", [str(SCRIPT)]),
            patch.object(
                probe, "probe", return_value={"status": 429, "outcome": "rate_limited"}
            ) as fetch,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(probe.main(), 2)
        fetch.assert_called_once()


if __name__ == "__main__":
    unittest.main()
