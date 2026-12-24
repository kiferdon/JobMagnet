"""Rendering settings and versioned renderer interfaces (synthetic values only)."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from pydantic import ValidationError

from job_watcher.config_content import ContentSettings
from job_watcher.contracts.rendering import (
    DriverResultV1,
    PROVEN_BUDGETS,
    RenderBudgets,
    RenderHealthV1,
    RenderRequestV1,
    RenderResultV1,
    RendererSelfTestV1,
    RenderingSettings,
)
from tests.live_helpers import live_config_data

NOW = datetime(2026, 11, 23, 12, tzinfo=UTC)
DOM = "<html><body><article><h1>Synthetic</h1></article></body></html>"


def request_data(**updates):
    data = {
        "schema_version": 1,
        "request_id": str(uuid4()),
        "url": "https://jobs.example.org/careers/42",
        "deadline_at": (NOW + timedelta(seconds=30)).isoformat(),
        "budgets": dict(PROVEN_BUDGETS, per_host_concurrency=1, global_outbound=2),
    }
    data.update(updates)
    return data


def result_data(**updates):
    data = {
        "schema_version": 1,
        "request_id": str(uuid4()),
        "status": "rendered",
        "final_url": "https://jobs.example.org/careers/42",
        "http_status": 200,
        "dom": DOM,
        "dom_sha256": sha256(DOM.encode()).hexdigest(),
        "counters": {
            "requests": 3,
            "wire_bytes": 10,
            "decoded_bytes": 20,
            "denied": 0,
            "outbound": 3,
        },
        "denials": [],
        "host_cooldowns": [],
        "sandbox_verified": True,
        "renderer": {
            "image_digest": "sha256:" + "a" * 64,
            "chromium_version": "140.0.7339.16",
            "driver_version": "b" * 64,
            "seccomp_profile_sha256": "c" * 64,
        },
        "request_log_sha256": "d" * 64,
        "started_at": NOW.isoformat(),
        "finished_at": (NOW + timedelta(seconds=3)).isoformat(),
    }
    data.update(updates)
    return data


class RenderingSettingsTests(unittest.TestCase):
    def test_disabled_by_default_and_fingerprint_unchanged(self):
        settings = ContentSettings()
        self.assertFalse(settings.rendering.enabled)
        self.assertEqual(settings.rendering.budgets.model_dump(), PROVEN_BUDGETS)
        # Adding the rendering block must not invalidate extraction caches.
        self.assertEqual(
            settings.extraction_fingerprint,
            "linkedin-discovery-v2:"
            "4f81b8f7bb759563e07ebcc43b350d53bb48de1a28eef5257ac14331add54804",
        )
        self.assertEqual(
            ContentSettings(enabled=True, host_interval_seconds=0).extraction_fingerprint,
            "linkedin-discovery-v2:"
            "7d8948c9570a9a78c9d7ab7cd7d857b6ddc5211a54f5d7b2ad42ff1d0289b284",
        )
        enabled = ContentSettings.model_validate_json(
            json.dumps(
                {
                    "enabled": True,
                    "host_interval_seconds": 0,
                    "rendering": {"enabled": True, "secret_file": "/run/secrets/render_control"},
                }
            )
        )
        self.assertEqual(
            enabled.extraction_fingerprint,
            ContentSettings(enabled=True, host_interval_seconds=0).extraction_fingerprint,
        )

    def test_budgets_never_exceed_proven_values(self):
        for key, value in PROVEN_BUDGETS.items():
            with self.subTest(key=key), self.assertRaises(ValidationError):
                RenderBudgets(**{key: value + 1})
        RenderBudgets(render_seconds=5, total_seconds=10, max_requests=10)
        with self.assertRaises(ValidationError):
            RenderBudgets(render_seconds=15, total_seconds=15)
        with self.assertRaises(ValidationError):
            RenderBudgets(max_bytes=1048576, max_response_bytes=2097152)

    def test_enabled_requires_gateway_url_secret_and_content(self):
        with self.assertRaises(ValidationError):
            RenderingSettings(enabled=True, secret_file=None)
        with self.assertRaises(ValidationError):
            RenderingSettings(enabled=True, gateway_url=None)
        for url in (
            "https://render-gateway:8790",
            "http://user:pw@render-gateway:8790",
            "http://render-gateway:8790/?x=1",
            "ftp://render-gateway",
            "http://",
        ):
            with self.subTest(url=url), self.assertRaises(ValidationError):
                RenderingSettings(enabled=True, gateway_url=url)
        RenderingSettings(enabled=True)
        with self.assertRaises(ValidationError):
            ContentSettings.model_validate_json(json.dumps({"rendering": {"enabled": True}}))

    def test_allowed_hosts_are_normalized_hostnames(self):
        settings = RenderingSettings(allowed_hosts=["jobs.example.org"])
        self.assertTrue(settings.host_allowed("jobs.example.org"))
        self.assertFalse(settings.host_allowed("other.example.org"))
        self.assertTrue(RenderingSettings().host_allowed("anything.example.org"))
        for hosts in (["JOBS.example.org"], ["a.example", "a.example"], ["10.0.0.1"], ["*.x.org"]):
            with self.subTest(hosts=hosts), self.assertRaises(ValidationError):
                RenderingSettings(allowed_hosts=hosts)

    def test_extra_fields_rejected(self):
        with self.assertRaises(ValidationError):
            RenderingSettings.model_validate_json(json.dumps({"enabled": False, "pool": 4}))

    def load_live(self, data):
        from job_watcher.config import load_config

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(data))
            return load_config(path, {})

    def test_live_rendering_belongs_only_to_web_reader(self):
        content = {"enabled": True, "rendering": {"enabled": True}}
        self.assertTrue(self.load_live(live_config_data(content=content)).content.rendering.enabled)
        data = live_config_data(content=content, role="web_reader", profiles=[])
        self.assertTrue(self.load_live(data).content.rendering.enabled)
        for role in ("matcher", "telegram_reader", "telegram_bot"):
            data = live_config_data(content=content, role=role, profiles=[])
            with self.subTest(role=role), self.assertRaises(ValueError):
                self.load_live(data)

    def test_scoped_runtime_keeps_rendering_only_for_web_reader(self):
        from job_watcher.config_live import LiveConfig
        from scripts.prepare_live_runtime import scoped_configurations

        master = LiveConfig.model_validate_json(
            json.dumps(live_config_data(content={"enabled": True, "rendering": {"enabled": True}}))
        )
        scoped = scoped_configurations(master)
        self.assertTrue(scoped["web_reader"]["content"]["rendering"]["enabled"])
        for role in ("telegram_reader", "matcher", "telegram_bot"):
            rendering = scoped[role]["content"].get("rendering", {"enabled": False})
            self.assertFalse(rendering["enabled"], role)


class RenderContractTests(unittest.TestCase):
    def test_request_round_trip_and_rejections(self):
        value = RenderRequestV1.model_validate_json(json.dumps(request_data()))
        again = RenderRequestV1.model_validate_json(value.model_dump_json())
        self.assertEqual(value, again)
        for changes in (
            {"schema_version": 2},
            {"url": "https://10.0.0.1/job"},
            {"url": "http://localhost/job"},
            {"url": "https://jobs.example.org:8443/job"},
            {"url": "file:///etc/passwd"},
            {"url": "https://user:pw@jobs.example.org/"},
            {"deadline_at": "2026-11-23T12:00:00"},
            {"budgets": dict(PROVEN_BUDGETS, per_host_concurrency=2, global_outbound=2)},
            {"budgets": dict(PROVEN_BUDGETS, per_host_concurrency=1, global_outbound=3)},
            {
                "budgets": dict(
                    PROVEN_BUDGETS, max_requests=51, per_host_concurrency=1, global_outbound=2
                )
            },
            {"extra": True},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                RenderRequestV1.model_validate_json(json.dumps(request_data(**changes)))

    def test_result_round_trip_and_consistency(self):
        value = RenderResultV1.model_validate_json(json.dumps(result_data()))
        self.assertEqual(value, RenderResultV1.model_validate_json(value.model_dump_json()))
        failed = RenderResultV1.model_validate_json(
            json.dumps(
                result_data(
                    status="render_incomplete",
                    dom=None,
                    dom_sha256=None,
                    denials=[{"code": "blocked_address", "host": "private.example"}],
                    host_cooldowns=[{"host": "jobs.example.org", "retry_at": NOW.isoformat()}],
                )
            )
        )
        self.assertIsNone(failed.dom)
        for changes in (
            {"dom_sha256": "0" * 64},
            {"dom": None},
            {"sandbox_verified": False},
            {"http_status": 404},
            {"final_url": None},
            {"final_url": "http://127.0.0.1/"},
            {"status": "render_failed"},
            {"status": "unknown"},
            {"dom": "x" * (2097152 + 1), "dom_sha256": sha256(b"x" * 2097153).hexdigest()},
            {"denials": [{"code": "Bad Code", "host": None}]},
            {"denials": [{"code": "blocked_address", "host": "h?q=secret"}]},
            {
                "counters": {
                    "requests": -1,
                    "wire_bytes": 0,
                    "decoded_bytes": 0,
                    "denied": 0,
                    "outbound": 0,
                }
            },
            {"started_at": "2026-11-23T12:00:00"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                RenderResultV1.model_validate_json(json.dumps(result_data(**changes)))

    def test_driver_selftest_and_health_shapes(self):
        session = str(uuid4())
        DriverResultV1.model_validate_json(
            json.dumps(
                {
                    "session_id": session,
                    "instance_id": "a" * 32,
                    "status": "rendered",
                    "final_url": "https://jobs.example.org/careers/42",
                    "http_status": 200,
                    "dom": DOM,
                    "settled": "quiet",
                    "failed_requests": 0,
                    "error_responses": 0,
                    "policy_denials": [],
                    "sandbox_verified": True,
                    "detail": None,
                }
            )
        )
        with self.assertRaises(ValidationError):
            DriverResultV1.model_validate_json(
                json.dumps({"session_id": session, "status": "rendered", "stack": "x"})
            )
        RendererSelfTestV1.model_validate_json(
            json.dumps(
                {
                    "instance_id": "a" * 32,
                    "passed": True,
                    "checks": {
                        "no_default_route": True,
                        "network_gateway_unreachable": True,
                        "internet_unreachable": True,
                        "ipv6_isolated": True,
                        "sandbox_verified": True,
                    },
                    "identity": {
                        "chromium_version": "140.0.7339.16",
                        "playwright_version": "1.55.0",
                        "driver_sha256": "b" * 64,
                        "browser_sha256": "e" * 64,
                    },
                }
            )
        )
        health = RenderHealthV1.model_validate_json(
            json.dumps(
                {
                    "schema_version": 1,
                    "ready": False,
                    "checks": {
                        "render_network_isolated": True,
                        "ip_forward_disabled": True,
                        "renderer_self_test": False,
                        "renderer_locked": True,
                        "lock_fresh": True,
                    },
                    "failures": ["renderer_self_test"],
                    "renderer": None,
                }
            )
        )
        self.assertFalse(health.ready)
        with self.assertRaises(ValidationError):
            RenderHealthV1.model_validate_json(
                json.dumps(
                    {
                        "schema_version": 1,
                        "ready": True,
                        "checks": {
                            "render_network_isolated": False,
                            "ip_forward_disabled": True,
                            "renderer_self_test": True,
                            "renderer_locked": True,
                            "lock_fresh": True,
                        },
                        "failures": [],
                        "renderer": None,
                    }
                )
            )


if __name__ == "__main__":
    unittest.main()
