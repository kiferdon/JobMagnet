"""Renderer build pins, seccomp delta and driver fail-closed rules (no Docker needed)."""

from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import re
import unittest
from unittest import mock
from uuid import UUID

from pydantic import ValidationError

from job_watcher.contracts.rendering import (
    DriverResultV1,
    RendererLock,
    RendererSelfTestV1,
    RenderJobV1,
)

ROOT = Path(__file__).resolve().parents[2]
SECCOMP = ROOT / "src" / "job_watcher" / "infrastructure" / "seccomp"


def load_driver():
    spec = importlib.util.spec_from_file_location(
        "renderer_driver", ROOT / "renderer" / "driver.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The containerized test image ships only tests and the installed package.
SOURCES = (ROOT / "renderer" / "driver.py").exists() and SECCOMP.exists()
driver = load_driver() if SOURCES else None


def setUpModule():
    if not SOURCES:
        raise unittest.SkipTest("renderer sources are not part of this checkout")


class SeccompDeltaTests(unittest.TestCase):
    def test_profile_is_docker_default_plus_exactly_clone_unshare_chroot(self):
        baseline = json.loads((SECCOMP / "docker-default.json").read_text())
        profile = json.loads((SECCOMP / "renderer.json").read_text())
        self.assertEqual(
            {k: v for k, v in profile.items() if k != "syscalls"},
            {k: v for k, v in baseline.items() if k != "syscalls"},
        )
        self.assertEqual(profile["syscalls"][:-1], baseline["syscalls"])
        delta = profile["syscalls"][-1]
        self.assertEqual(sorted(delta["names"]), ["chroot", "clone", "unshare"])
        self.assertEqual(delta["action"], "SCMP_ACT_ALLOW")
        self.assertFalse({"args", "includes", "excludes"} & set(delta))
        self.assertEqual(baseline["defaultAction"], "SCMP_ACT_ERRNO")


class LockAndBuildPinTests(unittest.TestCase):
    def setUp(self):
        path = ROOT / "config" / "renderer.lock.json"
        if not path.exists():
            self.skipTest("renderer lock not generated yet")
        self.lock = RendererLock.model_validate_json(path.read_bytes())

    def test_lock_matches_sources(self):
        digest = lambda path: sha256(path.read_bytes()).hexdigest()  # noqa: E731
        self.assertEqual(self.lock.driver_sha256, digest(ROOT / "renderer" / "driver.py"))
        self.assertEqual(
            self.lock.requirements_sha256, digest(ROOT / "renderer" / "requirements.lock")
        )
        self.assertEqual(self.lock.seccomp_profile_sha256, digest(SECCOMP / "renderer.json"))
        self.assertEqual(self.lock.seccomp_baseline_sha256, digest(SECCOMP / "docker-default.json"))

    def test_dockerfile_pins_base_hashes_and_kill_wrapper(self):
        text = (ROOT / "docker" / "renderer.Dockerfile").read_text()
        base = re.search(r"^ARG BASE_IMAGE=(\S+)$", text, re.M).group(1)
        self.assertEqual(base, self.lock.base_image)
        self.assertRegex(base, r"@sha256:[0-9a-f]{64}$")
        self.assertIn("--require-hashes", text)
        self.assertIn("--only-shell chromium", text)
        self.assertIn('ENTRYPOINT ["timeout", "--signal=KILL"', text)
        self.assertIn("USER 10001:10001", text)

    def test_every_requirement_is_hash_pinned(self):
        text = (ROOT / "renderer" / "requirements.lock").read_text()
        pins = re.findall(r"^([a-z0-9-]+)==([^ \\]+) \\$", text, re.M)
        self.assertIn(("playwright", self.lock.playwright_version), pins)
        blocks = re.split(r"\n(?=[a-z0-9-]+==)", text.split("\n", 7)[-1])
        for block in blocks:
            if "==" in block:
                self.assertIn("--hash=sha256:", block, block.split()[0])


class DriverRuleTests(unittest.TestCase):
    OWN = {"userns": "user:[1]", "pidns": "pid:[1]", "netns": "net:[1]"}

    def renderer(self, **changes):
        value = {
            "type": "renderer",
            "seccomp": "2",
            "userns": "user:[2]",
            "pidns": "pid:[2]",
            "netns": "net:[2]",
            "no_sandbox_flag": False,
        }
        value.update(changes)
        return value

    def test_sandbox_requires_seccomp_and_separate_namespaces(self):
        browser = {"type": "browser", "seccomp": "2", **self.OWN}
        self.assertTrue(driver.sandbox_verdict([browser, self.renderer()], self.OWN))
        self.assertFalse(driver.sandbox_verdict([browser], self.OWN))
        for changes in (
            {"seccomp": "0"},
            {"no_sandbox_flag": True},
            {"userns": "user:[1]"},
            {"pidns": "pid:[1]"},
            {"netns": "net:[1]"},
        ):
            with self.subTest(changes=changes):
                renderers = [self.renderer(), self.renderer(**changes)]
                self.assertFalse(driver.sandbox_verdict(renderers, self.OWN))

    def test_complete_content_rule(self):
        base = dict(
            http_status=200,
            settled="quiet",
            failed=0,
            errors=0,
            denials=set(),
            dom_bytes=10,
            sandbox=True,
        )
        self.assertEqual(driver.outcome(**base), "rendered")
        for changes, expected in (
            ({"sandbox": False}, "renderer_unavailable"),
            ({"http_status": 404}, "render_failed"),
            ({"http_status": None}, "render_failed"),
            ({"dom_bytes": driver.MAX_DOM + 1}, "dom_too_large"),
            ({"denials": {"blocked_address"}}, "render_incomplete"),
            ({"failed": 1}, "render_incomplete"),
            ({"errors": 1}, "rendered"),
            ({"settled": "timeout"}, "render_incomplete"),
        ):
            with self.subTest(changes=changes):
                self.assertEqual(driver.outcome(**dict(base, **changes)), expected)

    def test_route_and_arp_parsing(self):
        routes = "Iface\tDestination\tGateway\tFlags\neth0\t0001FA0A\t00000000\t0001\n"
        self.assertEqual(driver.default_routes(routes), [])
        self.assertEqual(
            driver.default_routes(routes + "eth0\t00000000\t0101FA0A\t0003\n"), ["eth0"]
        )
        arp = (
            "IP address HW type Flags HW address Mask Device\n"
            "10.250.1.1 0x1 0x0 00:00:00:00:00:00 * eth0\n"
        )
        self.assertFalse(driver.arp_complete(arp, "10.250.1.1"))
        self.assertTrue(driver.arp_complete(arp.replace(" 0x0 ", " 0x2 "), "10.250.1.1"))

    def test_posted_results_match_gateway_contract(self):
        job = {"session_id": "6f1f0c2e-8f4e-4b8f-9d55-1d8f3a1c0b11"}
        instance = "a" * 32
        for status, values in (
            ("rendered", {"dom": "<p>x</p>", "settled": "quiet", "http_status": 200}),
            ("render_failed", {"detail": "main_document", "final_url": None}),
            ("renderer_timeout", {}),
            ("render_incomplete", {"policy_denials": ["blocked_address"], "stack": "dropped"}),
        ):
            with self.subTest(status=status):
                body = driver._result(job, instance, status, **values)
                self.assertNotIn("stack", body)
                DriverResultV1.model_validate_json(json.dumps(body))

    def test_ipv6_exposure_on_render_interfaces_fails_the_self_test(self):
        zero = "0" * 32
        inet6 = {
            "link": "fe80000000000000004200fffe0a0102 05 40 20 80 eth0\n",
            "loopback": "00000000000000000000000000000001 01 80 10 80 lo\n",
            "ula": "fd000000000000000000000000000002 05 40 00 80 eth0\n",
            "global": "20010db8000000000000000000000002 05 40 00 80 eth0\n",
        }
        lo_reject = f"{zero} 00 {zero} 00 {zero} ffffffff 00000001 00000001 00200200 lo\n"
        via = "fd000000000000000000000000000001"
        default = f"{zero} 00 {zero} 00 {via} 00000400 00000001 00000000 00000003 eth0\n"
        self.assertEqual(driver.ipv6_exposure(inet6["link"] + inet6["loopback"], lo_reject), [])
        self.assertEqual(driver.ipv6_exposure("", ""), [])
        self.assertEqual(driver.ipv6_exposure(inet6["ula"], ""), ["address:eth0"])
        self.assertEqual(driver.ipv6_exposure(inet6["global"], ""), ["address:eth0"])
        self.assertEqual(driver.ipv6_exposure("", lo_reject + default), ["default_route:eth0"])
        self.assertEqual(driver.ipv6_exposure("garbage eth0\n", ""), ["unparseable"])
        checks = dict.fromkeys(
            ("no_default_route", "network_gateway_unreachable", "internet_unreachable"), True
        )
        checks["sandbox_verified"] = True
        selftest = {"instance_id": "a" * 32, "passed": True, "checks": checks}
        # The gateway refuses a self-test that does not prove IPv6 isolation.
        with self.assertRaises(ValidationError):
            RendererSelfTestV1.model_validate_json(json.dumps(selftest))
        checks["ipv6_isolated"] = False
        with self.assertRaises(ValidationError):
            RendererSelfTestV1.model_validate_json(json.dumps(selftest))
        RendererSelfTestV1.model_validate_json(json.dumps(dict(selftest, passed=False)))

    def test_result_post_names_its_session_and_fits_the_result_cap(self):
        job = RenderJobV1(
            session_id=UUID("6f1f0c2e-8f4e-4b8f-9d55-1d8f3a1c0b11"),
            url="https://jobs.example/job",
            render_seconds=5,
            max_dom_bytes=2048,
            max_result_bytes=4096,
        ).model_dump(mode="json")
        instance = "a" * 32
        calls = []

        def call(environ, method, path, body=None, timeout=10, headers=None):
            calls.append((method, path, body, headers))
            return 200, {"accepted": True}

        values = {"settled": "quiet", "http_status": 200, "sandbox_verified": True}
        with mock.patch.object(driver, "_call", side_effect=call):
            driver._post_result({}, job, instance, "rendered", dom="<p>x</p>", **values)
            # Escaping can grow a DOM under the DOM cap past the result cap.
            driver._post_result({}, job, instance, "rendered", dom='"' * 2000, **values)
        (_, path, small, headers), (_, _, large, _) = calls
        self.assertEqual(path, "/v1/result")
        self.assertEqual(
            headers, {"X-Render-Session": job["session_id"], "X-Render-Instance": instance}
        )
        self.assertEqual(small["status"], "rendered")
        self.assertEqual((large["status"], large.get("dom")), ("dom_too_large", None))
        for body in (small, large):
            encoded = json.dumps(body, ensure_ascii=False).encode()
            self.assertLessEqual(len(encoded), job["max_result_bytes"])
            DriverResultV1.model_validate_json(encoded)
        self.assertEqual(driver.dom_limit(job), 2048)
        self.assertEqual(driver.dom_limit({"max_dom_bytes": 10**9}), driver.MAX_DOM)

    def test_build_info_refuses_unlocked_browser(self):
        identity = {"browser_sha256": "1" * 64, "chromium_version": "1.2.3.4"}
        with mock.patch.object(driver, "build_identity", return_value=identity):
            with mock.patch("sys.stderr"):
                self.assertEqual(driver.main(["driver", "build-info", "2" * 64]), 2)
            with mock.patch.object(driver, "emit") as emitted:
                self.assertEqual(driver.main(["driver", "build-info", "1" * 64]), 0)
            emitted.assert_called_once_with(identity)
        with mock.patch("sys.stderr"):
            self.assertEqual(driver.main(["driver", "unknown"]), 2)

    def test_browser_never_inherits_proxy_or_credentials(self):
        self.assertEqual(set(driver.BROWSER_ENV), {"HOME", "PATH", "TZ"})
        self.assertIn("--disable-quic", driver.CHROMIUM_ARGS)
        self.assertIn("--proxy-bypass-list=<-loopback>", driver.CHROMIUM_ARGS)
        self.assertNotIn("--no-sandbox", driver.CHROMIUM_ARGS)


if __name__ == "__main__":
    unittest.main()
