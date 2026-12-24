from http.client import HTTPConnection
import json
from threading import Thread
import unittest


class DashboardTests(unittest.TestCase):
    def test_hirify_reader_logs_are_available_through_authenticated_http_route(self):
        self.login()
        status, _, body = self.request("GET", "/api/logs?services=web-reader&tail=20")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["services"], ["web-reader"])

    def setUp(self):
        from job_watcher.dashboard.server import create_server

        class Provider:
            def feed(self, filters):
                return {
                    "items": [
                        {
                            "id": "synthetic",
                            "score": "0.88",
                            "preview": "<img src=x onerror=alert(1)>private canary",
                        }
                    ],
                    "total": 1,
                }

            def item(self, ident, publication=0):
                return {"id": ident, "publications": [{"text": "synthetic body"}]}

            def status(self):
                return {"services": [{"service": "matcher", "state": "running"}]}

            def source_stats(self, *, days=30, minimum_sample=20):
                return {"sources": [], "days": days, "minimum_sample": minimum_sample}

            def logs(self, services, tail):
                return {"text": "matcher | actual synthetic stdout line", "services": services}

            def control(self, action):
                return {"action": action, "state": "running"}

        self.server = create_server(("127.0.0.1", 0), Provider(), "synthetic-private-access-key")
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port
        self.cookie = None

    def request(self, method, path, data=None, headers=None):
        values = {**(headers or {})}
        if self.cookie:
            values["Cookie"] = self.cookie
        body = json.dumps(data).encode() if data is not None else None
        if body is not None:
            values["Content-Type"] = "application/json"
        connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
        connection.request(method, path, body, values)
        response = connection.getresponse()
        result = (response.status, dict(response.getheaders()), response.read())
        connection.close()
        return result

    def login(self):
        status, headers, body = self.request(
            "POST", "/api/session", {"key": "synthetic-private-access-key"}
        )
        self.assertEqual(status, 200)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        self.cookie = headers["Set-Cookie"].split(";")[0]

    def test_private_api_requires_login_and_allows_authenticated_feed(self):
        status, _, body = self.request("GET", "/api/feed")
        self.assertEqual(status, 401)
        self.assertNotIn(b"private canary", body)
        self.assertEqual(self.request("POST", "/api/session", {"key": "wrong"})[0], 401)
        self.login()
        status, _, body = self.request("GET", "/api/feed")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["items"][0]["score"], "0.88")
        self.assertNotIn(b"synthetic-private-access-key", body)

    def test_host_origin_and_request_size_guards(self):
        self.assertEqual(self.request("GET", "/", headers={"Host": "attacker.example"})[0], 403)
        self.assertEqual(
            self.request(
                "POST",
                "/api/session",
                {"key": "synthetic-private-access-key"},
                {"Origin": "https://attacker.example"},
            )[0],
            403,
        )
        self.assertEqual(self.request("POST", "/api/session", {"key": "x" * 10000})[0], 413)

    def test_routes_filters_and_actions_cannot_become_shell_or_file_access(self):
        self.login()
        for path in ["/../../secrets/telegram-bot.json", "/static/../../private/key"]:
            self.assertEqual(self.request("GET", path)[0], 404)
        for path in [
            "/api/feed?sort=score%3Brm",
            "/api/feed?limit=9999",
            "/api/item?id=--help",
            "/api/logs?services=matcher%3Bwhoami",
            "/api/source-stats?days=0",
            "/api/source-stats?days=30%3Bwhoami",
            "/api/source-stats?source=--help",
        ]:
            self.assertEqual(self.request("GET", path)[0], 400, path)
        self.assertEqual(self.request("POST", "/api/control", {"action": "rm -rf /"})[0], 400)
        self.assertEqual(self.request("POST", "/api/control", {"action": "stop"})[0], 200)

    def test_source_statistics_are_available_only_after_local_login(self):
        self.assertEqual(self.request("GET", "/api/source-stats")[0], 401)
        self.login()
        status, _, body = self.request("GET", "/api/source-stats?days=7&minimum_sample=5")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"sources": [], "days": 7, "minimum_sample": 5})

    def test_actual_console_data_and_safe_static_shell_are_served(self):
        self.login()
        status, _, body = self.request("GET", "/api/logs?services=matcher&tail=20")
        self.assertEqual(status, 200)
        self.assertIn("stdout line", json.loads(body)["text"])
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Content-Security-Policy", headers)
        self.assertNotIn(b"private canary", body)
        self.assertEqual(self.request("GET", "/app.js")[0], 200)
        self.assertEqual(self.request("GET", "/style.css")[0], 200)


class RetrievalCauseTests(unittest.TestCase):
    """Actual retrieval causes stay distinct from AI scoring and carry safe metadata only."""

    def describe(self, status, **values):
        from job_watcher.matcher.feed import describe_retrieval

        return describe_retrieval(status=status, **values)

    def test_extraction_and_render_causes_have_distinct_labels(self):
        cases = {
            "missing_description": ("extraction", "description"),
            "unsupported_extraction": ("extraction", "not supported"),
            "render_required": ("render", "JavaScript"),
            "renderer_unavailable": ("render", "renderer"),
        }
        for code, (family, words) in cases.items():
            with self.subTest(code=code):
                view = self.describe("failed", error_code=code, stage="extraction")
                self.assertEqual((view["cause"], view["family"]), (code, family))
                self.assertEqual(view["phase"], "retrieval")
                self.assertIn(words, view["label"])
                self.assertFalse(view["retry_eligible"])

    def test_access_like_codes_are_one_family_without_bypass_wording(self):
        for code in ["access_denied", "login_required", "challenge_required", "rate_limited"]:
            with self.subTest(code=code):
                view = self.describe("failed", error_code=code, http_status=403)
                self.assertEqual(view["family"], "access")
                self.assertEqual(view["cause"], code)

    def test_network_stages_and_attempts_are_visible(self):
        expected = {
            "connect": "while connecting",
            "tls": "TLS handshake",
            "headers": "response headers",
            "body": "response body",
            "dns": "hostname",
        }
        for stage, words in expected.items():
            with self.subTest(stage=stage):
                view = self.describe("failed", error_code="timeout", stage=stage, attempts=2)
                self.assertEqual((view["family"], view["stage"]), ("network", stage))
                self.assertIn(words, view["label"])
                self.assertIn("2 connection attempts", view["label"])
        partial = self.describe("failed", error_code="partial_response", stage="body")
        self.assertEqual((partial["cause"], partial["family"]), ("partial_response", "network"))
        limit = self.describe("failed", error_code="attempt_limit", stage="connect", attempts=6)
        self.assertEqual((limit["cause"], limit["attempts"]), ("attempt_limit", 6))
        self.assertIn("attempt limit", limit["label"])
        self.assertEqual(
            self.describe("failed", error_code="timeout", attempts=900)["attempts"], 64
        )
        for bad in [-1, "3", True, None]:
            self.assertIsNone(
                self.describe("failed", error_code="timeout", attempts=bad)["attempts"]
            )

    def test_pending_and_scheduled_retry_are_retrieval_not_scoring(self):
        pending = self.describe("pending")
        self.assertEqual((pending["cause"], pending["phase"]), ("pending", "retrieval"))
        retry = self.describe(
            "retrying",
            error_code="timeout",
            stage="headers",
            retry_after="2026-11-20T10:00:00+00:00",
        )
        self.assertEqual((retry["cause"], retry["family"]), ("scheduled_retry", "network"))
        self.assertTrue(retry["retry_eligible"])
        self.assertEqual(retry["code"], "timeout")
        self.assertIn("Retry scheduled", retry["label"])
        self.assertIn("response headers", retry["label"])

    def test_discovery_outcomes_and_stale_scope(self):
        found = self.describe(
            "discovery", discovery=dict(status="complete", complete=True, links=2)
        )
        self.assertEqual((found["cause"], found["phase"]), ("discovery", "discovery"))
        self.assertIn("2", found["label"])
        empty = self.describe(
            "discovery", discovery=dict(status="complete", complete=True, links=0)
        )
        self.assertEqual(empty["cause"], "discovery_empty")
        partial = self.describe(
            "discovery", discovery=dict(status="partial", complete=False, links=1)
        )
        self.assertEqual(partial["cause"], "discovery_partial")
        stale = self.describe(
            "failed",
            error_code="timeout",
            stage="connect",
            discovery=dict(status="failed", complete=None, links=None),
        )
        self.assertEqual(stale["cause"], "timeout")
        self.assertTrue(stale["discovery_stale"])
        self.assertIn("previous links kept", stale["label"])

    def test_removed_and_stale_bindings(self):
        removed = self.describe("failed", error_code="timeout", active=False)
        self.assertEqual((removed["cause"], removed["phase"]), ("removed", "removed"))
        stale = self.describe("fetched", binding="stale")
        self.assertEqual(stale["binding"], "stale")
        self.assertIn("not confirmed", stale["label"])

    def test_actual_ai_scoring_is_separate_from_retrieval(self):
        scoring = self.describe("fetched", ai_scoring=True)
        self.assertEqual((scoring["cause"], scoring["phase"]), ("fetched", "ai_scoring"))
        self.assertIn("AI scoring", scoring["label"])
        done = self.describe("cached")
        self.assertEqual(done["phase"], "complete")

    def test_unknown_codes_are_displayed_generically(self):
        view = self.describe("failed", error_code="brand_new_code")
        self.assertEqual((view["cause"], view["family"]), ("brand_new_code", "other"))
        self.assertIn("brand new code", view["label"])
        self.assertIsNone(self.describe("failed", error_code="Bad Code<script>")["code"])

    def test_safe_target_drops_credentials_queries_and_token_like_paths(self):
        from job_watcher.matcher.feed import safe_target

        self.assertEqual(
            safe_target("https://user:secret@Jobs.Example.COM:8443/a/b?token=SECRET#frag"),
            "jobs.example.com/a/b",
        )
        long = safe_target("https://example.com/reset/" + "a1" * 40 + "/view")
        self.assertNotIn("a1a1a1", long)
        self.assertTrue(long.startswith("example.com/reset/"))
        self.assertLessEqual(len(safe_target("https://example.com/" + "x/" * 400)), 200)
        self.assertIsNone(safe_target(None))
        self.assertIsNone(safe_target("javascript:alert(1)"))


class DashboardStaticTests(unittest.TestCase):
    def test_retrieval_details_render_through_text_nodes_only(self):
        from pathlib import Path

        import job_watcher.dashboard as dashboard

        script = (Path(dashboard.__file__).parent / "static" / "app.js").read_text()
        for sink in ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("]:
            self.assertNotIn(sink, script)
        for field in [
            "retrieval.label",
            "retrieval.target",
            "retrieval.attempts",
            "retrieval.extractor_version",
            "retrieval.retry_eligible",
            "ai_scoring",
        ]:
            self.assertIn(field, script)
