import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import socket
import subprocess
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch
import warnings
from urllib.request import urlopen


class LauncherTests(unittest.TestCase):
    def test_web_reader_status_uses_seven_day_counts(self):
        from job_watcher.dashboard.status import format_status

        web_reader = {
            "service": "web-reader",
            "state": "running",
            "failed_jobs": 4532,
            "unfinished_jobs": 195,
            "pending_outbox": 3,
        }
        snapshot = {
            "checked_at": "2026-12-21T09:00:00+00:00",
            "services": [web_reader],
        }
        legacy = format_status(snapshot)
        self.assertIn("7-day work counts unavailable", legacy)
        self.assertNotIn("4532", legacy)
        web_reader["work_last_7_days"] = {
            "failed_jobs": 10,
            "unfinished_jobs": 194,
            "pending_outbox": 0,
        }
        status = format_status(snapshot)
        self.assertIn("web-reader (7d)   10 failed jobs, 194 unfinished jobs", status)
        self.assertNotIn("4532", status)
        self.assertNotIn("unpublished", status)

    def test_status_surfaces_failed_digest_and_groups_source_errors(self):
        from job_watcher.dashboard.launcher import main

        snapshot = {
            "checked_at": "2026-12-21T09:00:00+00:00",
            "operation": None,
            "services": [
                {"service": "postgres", "state": "running", "health": "healthy"},
                {"service": "rabbitmq", "state": "exited"},
                {
                    "service": "telegram-bot",
                    "state": "running",
                    "health": "healthy",
                    "bound": True,
                    "digests": {
                        "enabled": True,
                        "timezone": "Asia/Yekaterinburg",
                        "next_run_at": "2026-12-22T05:00:00+00:00",
                        "recent_runs": [
                            {
                                "run_id": "private-run-detail",
                                "scheduled_at": "2026-12-21T05:00:00+00:00",
                                "state": "ready",
                                "failed_parts": 1,
                                "error_codes": ["transport_failure"],
                            },
                            {"scheduled_at": "2026-12-20T05:00:00+00:00", "state": "sent"},
                        ],
                    },
                },
                {
                    "service": "telegram-reader",
                    "state": "running",
                    "sources": [
                        {
                            "source_id": f"source-{i}",
                            "needs_attention": True,
                            "last_error_code": "flood_wait",
                        }
                        for i in range(20)
                    ],
                },
            ],
        }
        with patch("job_watcher.dashboard.launcher.ComposeProvider") as provider:
            provider.return_value.apps = ["telegram-bot", "telegram-reader", "matcher"]
            provider.return_value.status.return_value = snapshot
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["status"]), 0)
            lines = output.getvalue().splitlines()
            self.assertLessEqual(len(lines), 5)
            self.assertIn("3/5 running", lines[0])
            self.assertIn("rabbitmq exited", lines[1])
            self.assertIn("matcher missing", lines[1])
            self.assertIn(
                "Dec 21 10:00 +05 delivery failed (1 failed, transport_failure)", lines[2]
            )
            self.assertIn("last sent run Dec 20 10:00 +05", lines[2])
            self.assertIn("next Dec 22 10:00 +05", lines[2])
            self.assertIn("20/20 need attention (flood_wait)", lines[4])
            self.assertNotIn("private-run-detail", output.getvalue())

            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["status", "--json"]), 0)
            self.assertEqual(json.loads(output.getvalue()), snapshot)

    def test_status_accepts_older_bot_diagnostics_and_shows_when_due(self):
        from job_watcher.dashboard.status import format_status

        snapshot = {
            "checked_at": "2026-12-21T09:00:00+00:00",
            "services": [
                {
                    "service": "telegram-bot",
                    "state": "running",
                    "paused": True,
                    "send_blocked_code": "unauthorized",
                    "poller": {"last_error_code": "transport_failure"},
                    "digests": {
                        "enabled": True,
                        "next_run_at": "2026-12-21T06:00:00+00:00",
                        "recent_runs": [
                            {
                                "scheduled_at": "2026-12-20T05:00:00+00:00",
                                "state": "ready",
                                "failed_parts": 1,
                            },
                        ],
                    },
                },
                {"service": "matcher", "state": "running", "status_error": "unavailable"},
            ],
        }
        result = format_status(snapshot)
        self.assertIn("delivery failed (1 failed)", result)
        self.assertIn("scheduler due since Dec 21 11:00 +05", result)
        self.assertIn("notifications paused", result)
        self.assertIn("polling error transport_failure", result)
        self.assertIn("sending blocked (unauthorized)", result)
        self.assertIn("matcher diagnostics unavailable", result)

    def test_dashboard_health_bypasses_proxy_when_loopback_is_not_exempt(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        from job_watcher.dashboard.launcher import _health
        from job_watcher.dashboard.server import create_server

        proxied_requests = []

        class ProxyHandler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                proxied_requests.append(self.path)
                self.send_response(502)
                self.send_header("Content-Length", "0")
                self.end_headers()

        dashboard = create_server(("127.0.0.1", 0), object(), "synthetic-private-access-key")
        dashboard.instance = "synthetic-instance"
        proxy = ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
        for server in (dashboard, proxy):
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        proxy_url = f"http://127.0.0.1:{proxy.server_port}"
        with (
            patch.dict(
                "os.environ",
                {
                    "http_proxy": proxy_url,
                    "HTTP_PROXY": proxy_url,
                    "no_proxy": "localhost",
                    "NO_PROXY": "localhost",
                },
            ),
            patch("urllib.request._opener", None),
        ):
            self.assertTrue(_health(dashboard.server_port, dashboard.instance))
            self.assertFalse(_health(dashboard.server_port, "another-instance"))
        self.assertEqual(proxied_requests, [])

    def test_dashboard_process_starts_authenticates_and_stops_in_path_with_spaces(self):
        from job_watcher.dashboard.launcher import ensure_dashboard, stop_dashboard, open_dashboard

        with tempfile.TemporaryDirectory(prefix="monitor workspace ") as directory:
            root = Path(directory)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            unraisable = []
            with (
                warnings.catch_warnings(),
                patch("sys.unraisablehook", lambda item: unraisable.append(item.exc_value)),
            ):
                warnings.simplefilter("error", ResourceWarning)
                data = ensure_dashboard(root, port)
            try:
                with urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as response:
                    self.assertEqual(json.load(response)["instance"], data["instance"])
                urls = []
                open_dashboard(
                    root, port, browser=lambda url: urls.append(url) or True, terminal=True
                )
                self.assertIn("?view=terminal#key=", urls[0])
                key = (root / "private/dashboard/access.key").read_text().strip()
                self.assertIn("#key=" + key, urls[0])
                self.assertEqual(
                    (root / "private/dashboard/access.key").stat().st_mode & 0o777, 0o600
                )
                self.assertEqual(ensure_dashboard(root, port)["pid"], data["pid"])
            finally:
                stop_dashboard(root)
            self.assertFalse((root / "private/dashboard/process.json").exists())
            self.assertFalse(
                unraisable,
                "The launcher abandoned a live child process without lifecycle ownership",
            )

    def test_separate_control_clients_serialize_their_real_process_boundaries(self):
        from job_watcher.dashboard.provider import ComposeProvider

        first_started = Event()
        release = Event()
        second_started = Event()

        class Process:
            def __init__(self, blocked):
                self.blocked = blocked
                self.stdout = self.lines()

            def lines(self):
                if self.blocked:
                    release.wait(3)
                yield "Controlled operation output\n"

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                release.set()

        with tempfile.TemporaryDirectory() as directory:

            def first(args, **kwargs):
                first_started.set()
                return Process(True)

            def second(args, **kwargs):
                second_started.set()
                return Process(False)

            one = ComposeProvider(Path(directory), popen=first)
            two = ComposeProvider(Path(directory), popen=second)
            one.control("start")
            self.assertTrue(first_started.wait(1))
            two.control("stop")
            try:
                self.assertFalse(
                    second_started.wait(0.2), "Concurrent start and stop were both executed"
                )
            finally:
                release.set()
            self.assertTrue(second_started.wait(2))

    def test_provider_controls_fixed_project_without_waiting_for_slow_status(self):
        from job_watcher.dashboard.provider import ComposeProvider

        entered = Event()
        release = Event()
        finished = Event()
        commands = []

        class Process:
            stdout = io.StringIO("Stopped synthetic services\n")

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

        def run(args, **kwargs):
            entered.set()
            release.wait(3)
            return subprocess.CompletedProcess(args, 0, "[]", "")

        def popen(args, **kwargs):
            commands.append(args)
            return Process()

        with tempfile.TemporaryDirectory(prefix="monitor path ") as directory:
            provider = ComposeProvider(Path(directory), runner=run, popen=popen)
            reader = Thread(target=provider.status, daemon=True)
            reader.start()
            self.assertTrue(entered.wait(1))

            def stop():
                provider.control("stop")
                finished.set()

            worker = Thread(target=stop, daemon=True)
            worker.start()
            try:
                self.assertTrue(
                    finished.wait(1), "A slow status read blocked the operating controls"
                )
            finally:
                release.set()
                reader.join(4)
                worker.join(4)
            deadline = time.monotonic() + 2
            while not commands and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIn("jobmagnique-live", commands[0])
            self.assertEqual(commands[0][-1], "stop")
            self.assertNotIn("--volumes", commands[0])
            self.assertIn(str(Path(directory) / "compose.yaml"), commands[0])

    def test_enabled_rendering_adds_its_overlays_profile_and_services_to_start(self):
        from job_watcher.dashboard.provider import ComposeProvider

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "private/live").mkdir(parents=True)
            config = root / "private/live/web-reader.json"
            config.write_text(json.dumps({"content": {"enabled": True}}))
            plain = ComposeProvider(root)
            self.assertNotIn("--profile", plain.prefix)
            self.assertNotIn("renderer", plain.apps)

            config.write_text(
                json.dumps({"content": {"enabled": True, "rendering": {"enabled": True}}})
            )
            commands = []

            class Process:
                stdout = io.StringIO("")

                def wait(self, timeout=None):
                    return 0

            provider = ComposeProvider(
                root, popen=lambda args, **kw: commands.append(args) or Process()
            )
            self.assertIn(str(root / "docker" / "compose.rendering.yaml"), provider.prefix)
            self.assertIn(str(root / "docker" / "compose.live.rendering.yaml"), provider.prefix)
            self.assertEqual(provider.prefix[-2:], ["--profile", "rendering"])
            with patch("job_watcher.dashboard.worker_lifecycle.ensure_worker"):
                provider.control("start")
                deadline = time.monotonic() + 2
                while provider.operation["state"] == "running" and time.monotonic() < deadline:
                    time.sleep(0.01)
            self.assertEqual(
                commands[0][-4:], ["matcher", "telegram-bot", "render-gateway", "renderer"]
            )
            self.assertIn("web-reader", commands[0])

    def test_launcher_help_is_real_and_does_not_require_private_configuration(self):
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run(
            [str(root / "jobmagnet"), "help"],
            cwd="/tmp",
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0)
        for name in ["start", "stop", "status", "dashboard", "logs"]:
            self.assertIn(name, result.stdout)
        self.assertNotIn("access.key=", result.stdout)
