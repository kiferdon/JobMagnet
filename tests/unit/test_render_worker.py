"""Worker-side render client preflight and runtime wiring (loopback fake gateway)."""

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import tempfile
import threading
import unittest
from uuid import uuid4

from job_watcher.contracts.rendering import (
    PROVEN_BUDGETS,
    RenderRequestV1,
    RenderingSettings,
)
from job_watcher.web_reader import render_gateway as gw
from job_watcher.web_reader.render_worker import RenderClient, attempt_request_id

SECRET = "k" * 40
HEALTHY = {
    "schema_version": 1,
    "ready": True,
    "checks": dict.fromkeys(
        (
            "render_network_isolated",
            "ip_forward_disabled",
            "renderer_self_test",
            "renderer_locked",
            "lock_fresh",
        ),
        True,
    ),
    "failures": [],
    "renderer": None,
}


class FakeGateway:
    def __init__(self, test, health=HEALTHY, result=None):
        self.health = health
        self.result = result
        self.calls = []
        self.stop = threading.Event()
        test.addCleanup(self.stop.set)
        listener = gw.Listener(("127.0.0.1", 0), self.handle, self.stop, max_connections=4)
        listener.start()
        self.url = "http://localhost:%d" % listener.address[1]

    def handle(self, sock):
        request = gw.read_request(gw.Reader(sock), max_body=65536)
        self.calls.append((request.method, request.target, request.headers.get("authorization")))
        if request.headers.get("authorization") != "Bearer " + SECRET:
            return gw._error(sock, 401, "unauthorized")
        if request.target == "/v1/health":
            return gw._json(sock, 200, self.health)
        body = json.loads(request.body)
        value = self.result(body) if callable(self.result) else self.result
        return gw._json(sock, 200, value)


def make_request():
    return RenderRequestV1(
        request_id=uuid4(),
        url="https://jobs.example.org/job/1",
        deadline_at=datetime.now(UTC) + timedelta(seconds=30),
        budgets=dict(PROVEN_BUDGETS, per_host_concurrency=1, global_outbound=2),
    )


def failed_result(body, status="render_incomplete", request_id=None):
    now = datetime.now(UTC).isoformat()
    return {
        "schema_version": 1,
        "request_id": request_id or body["request_id"],
        "status": status,
        "counters": dict.fromkeys(
            ("requests", "wire_bytes", "decoded_bytes", "denied", "outbound"), 0
        ),
        "started_at": now,
        "finished_at": now,
    }


class RenderClientTests(unittest.TestCase):
    def client(self, gateway, secret=SECRET):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "secret"
        path.write_text(secret + "\n")
        settings = RenderingSettings(enabled=True, gateway_url=gateway.url, secret_file=path)
        return RenderClient(settings)

    def test_result_passes_through_after_healthy_preflight(self):
        gateway = FakeGateway(self, result=failed_result)
        request = make_request()
        result = self.client(gateway).render(request)
        self.assertEqual(
            (result.status, result.request_id), ("render_incomplete", request.request_id)
        )
        self.assertEqual(
            [c[:2] for c in gateway.calls], [("GET", "/v1/health"), ("POST", "/v1/render")]
        )
        self.assertTrue(all(c[2] == "Bearer " + SECRET for c in gateway.calls))

    def test_preflight_fails_closed(self):
        unhealthy = dict(
            HEALTHY,
            ready=False,
            checks=dict(HEALTHY["checks"], render_network_isolated=False),
            failures=["render_network_isolated"],
        )
        gateway = FakeGateway(self, health=unhealthy, result=failed_result)
        self.assertEqual(self.client(gateway).render(make_request()).status, "renderer_unavailable")
        self.assertEqual([c[1] for c in gateway.calls], ["/v1/health"])
        gateway = FakeGateway(self, health={"ready": True}, result=failed_result)
        self.assertEqual(self.client(gateway).render(make_request()).status, "renderer_unavailable")

    def test_secret_problems_never_contact_the_gateway(self):
        gateway = FakeGateway(self, result=failed_result)
        self.assertEqual(
            self.client(gateway, secret="short").render(make_request()).status,
            "renderer_unavailable",
        )
        settings = RenderingSettings(
            enabled=True, gateway_url=gateway.url, secret_file=Path("/nonexistent/secret")
        )
        self.assertEqual(
            RenderClient(settings).render(make_request()).status, "renderer_unavailable"
        )
        self.assertEqual(gateway.calls, [])

    def test_wrong_or_invalid_results_are_unavailable(self):
        for result in (
            lambda body: failed_result(body, request_id=str(uuid4())),
            lambda body: {"status": "rendered"},
            lambda body: dict(failed_result(body), dom="<p>smuggled</p>"),
        ):
            with self.subTest(result=result):
                gateway = FakeGateway(self, result=result)
                self.assertEqual(
                    self.client(gateway).render(make_request()).status, "renderer_unavailable"
                )

    def test_unreachable_gateway_is_unavailable(self):
        settings = RenderingSettings(enabled=True, gateway_url="http://localhost:9")
        client = RenderClient(settings)
        client._secret = lambda: SECRET.encode()
        self.assertEqual(client.render(make_request()).status, "renderer_unavailable")


class AttemptRequestIdTests(unittest.TestCase):
    def test_each_attempt_has_its_own_stable_request_id(self):
        render_id = uuid4()
        ids = [attempt_request_id(render_id, attempt) for attempt in (1, 2, 3)]
        self.assertEqual(len(set(ids)), 3)
        self.assertNotIn(render_id, ids)
        # Stable: a replayed HTTP call of the same attempt reuses its key.
        self.assertEqual(ids, [attempt_request_id(render_id, attempt) for attempt in (1, 2, 3)])
        self.assertNotEqual(attempt_request_id(uuid4(), 1), ids[0])


class RuntimeWiringTests(unittest.TestCase):
    def test_render_worker_runs_only_when_enabled_in_web_reader(self):
        from types import SimpleNamespace

        from job_watcher.config_content import ContentSettings
        from job_watcher.config_live import LiveConfig
        from job_watcher.infrastructure import runtime
        from tests.live_helpers import live_config_data

        def targets(content):
            config = LiveConfig.model_validate_json(
                json.dumps(live_config_data(role="web_reader", profiles=[], content=content))
            )
            return runtime.process_targets(SimpleNamespace(service="web_reader", config=config))

        self.assertNotIn(runtime._render_worker, targets({"enabled": True}))
        self.assertNotIn(runtime._render_worker, targets({"enabled": False}))
        self.assertIn(
            runtime._render_worker, targets({"enabled": True, "rendering": {"enabled": True}})
        )
        self.assertFalse(ContentSettings().rendering.enabled)


if __name__ == "__main__":
    unittest.main()
