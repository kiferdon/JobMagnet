from datetime import UTC, datetime
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError, URLError


class Response(BytesIO):
    status = 200
    headers = {}


class Opener:
    def __init__(self, value):
        self.value = value
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        if isinstance(self.value, Exception):
            raise self.value
        return Response(json.dumps(self.value).encode())


class HirifyApiTests(unittest.TestCase):
    def test_non_json_http_errors_preserve_rate_limit_and_authentication_policy(self):
        from job_watcher.web_reader.hirify_api import HirifyError

        for status, code in [
            (429, "hirify_rate_limited"),
            (401, "hirify_unauthenticated"),
            (403, "hirify_access_restricted"),
        ]:
            error = HTTPError(
                "https://api.hirify.me",
                status,
                "Error",
                {"Retry-After": "3600"},
                BytesIO(b"<html>Temporary gateway response</html>"),
            )
            with self.subTest(status=status), self.assertRaises(HirifyError) as raised:
                self.client(Opener(error)).request("GET", "/me")
            self.assertEqual(raised.exception.code, code)
            self.assertEqual(raised.exception.retry_after, 3600)
            self.assertEqual(raised.exception.defer, status == 429)

    def client(self, opener):
        from job_watcher.web_reader.hirify_api import HirifyClient

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "key.txt"
        path.write_text("synthetic-private-key\n")
        path.chmod(0o600)
        return HirifyClient(path, opener=opener)

    def test_documented_read_uses_numeric_id_and_fixed_https_origin(self):
        opener = Opener({"ok": True, "data": {"vacancy_id": 123}})
        client = self.client(opener)
        self.assertEqual(client.read_vacancy(123), {"vacancy_id": 123})
        request = opener.requests[0]
        self.assertEqual(request.full_url, "https://api.hirify.me/api/agent/vacancies/123")
        self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-private-key")
        for path in ["https://evil.test/", "//evil.test/me", "/vacancies/slug", "/../me", "/keys"]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                client.request("GET", path)
        self.assertEqual(len(opener.requests), 1)

    def test_429_retains_server_reset_and_safe_error_code(self):
        from job_watcher.web_reader.hirify_api import HirifyError

        body = {
            "ok": False,
            "error": {
                "code": "reasonable_rate_limit_exceeded",
                "retry_after": 3600,
                "quota": {"reset_at": "2026-10-27T00:00:00+04:00"},
                "message": "private text",
            },
        }
        error = HTTPError(
            "https://api.hirify.me",
            429,
            "Limited",
            {"Retry-After": "7200"},
            BytesIO(json.dumps(body).encode()),
        )
        client = self.client(Opener(error))
        with self.assertRaises(HirifyError) as raised:
            client.request("GET", "/me")
        self.assertEqual(raised.exception.retry_after, 7200)
        self.assertEqual(raised.exception.reset_at, datetime(2026, 10, 26, 20, tzinfo=UTC))
        self.assertNotIn("private text", str(raised.exception))

    def test_redirect_transport_and_action_required_do_not_silently_retry(self):
        from job_watcher.web_reader.hirify_api import HirifyError

        for error in [
            HTTPError(
                "https://api.hirify.me",
                302,
                "Redirect",
                {"Location": "https://evil.test"},
                BytesIO(b""),
            ),
            URLError("private diagnostic"),
            HTTPError(
                "https://api.hirify.me",
                403,
                "Notice",
                {},
                BytesIO(
                    json.dumps(
                        {
                            "ok": False,
                            "error": {
                                "code": "action_required",
                                "notice": {"title": "Review", "message": "Owner action"},
                            },
                        }
                    ).encode()
                ),
            ),
        ]:
            opener = Opener(error)
            with self.subTest(error=type(error).__name__), self.assertRaises(HirifyError):
                self.client(opener).request("GET", "/me")
            self.assertEqual(len(opener.requests), 1)

    def test_invalid_success_and_wrong_vacancy_are_rejected(self):
        from job_watcher.web_reader.hirify_api import HirifyError

        for value in [
            {"ok": True},
            {"ok": True, "data": []},
            {"ok": True, "data": {"vacancy_id": 456}},
        ]:
            with self.subTest(value=value), self.assertRaises(HirifyError):
                self.client(Opener(value)).read_vacancy(123)

    def test_real_opener_never_follows_redirects(self):
        from urllib.request import Request
        from job_watcher.web_reader.hirify_api import NoRedirect

        self.assertIsNone(
            NoRedirect().redirect_request(
                Request("https://api.hirify.me"), None, 302, "Found", {}, "https://evil.test"
            )
        )
