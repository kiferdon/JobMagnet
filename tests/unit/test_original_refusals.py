"""Nonstandard upstream responses stay inside the existing wire contract."""

import unittest

from job_watcher.config_content import ContentSettings
from job_watcher.web_reader.original_processor import OriginalProcessor, _http_code
from job_watcher.web_reader.safe_http import FetchError
from tests.integration.test_original_processor import request


class OriginalRefusalTests(unittest.TestCase):
    def test_nonstandard_999_is_a_descriptive_terminal_access_refusal(self):
        error = FetchError("http_error", host="www.linkedin.com", http_status=999)
        self.assertEqual(_http_code(error), "access_denied")
        result = OriginalProcessor(ContentSettings(enabled=True))._failure_result(
            request(), "access_denied", error.host, error.http_status
        )
        self.assertIsNone(result.http_status)
        self.assertIsNone(result.retry_after)
        self.assertIn("HTTP 999", result.message)
        self.assertEqual(result.error_code, "access_denied")
