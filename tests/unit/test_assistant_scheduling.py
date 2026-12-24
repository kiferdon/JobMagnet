import os
from pathlib import Path
import tempfile
import unittest


class AdmissionTests(unittest.TestCase):
    def test_bounded_interactive_bursts_and_aged_writer(self):
        from job_watcher.dashboard.inference_admission import choose_ticket

        queue = [
            dict(id="a", component="assistant", created=100),
            dict(id="m", component="matcher", created=90),
            dict(id="w", component="writer", created=95),
        ]
        self.assertEqual(choose_ticket(queue, 0, 110)["id"], "a")
        self.assertEqual(choose_ticket(queue, 3, 110)["id"], "m")
        self.assertEqual(choose_ticket(queue, 0, 280)["id"], "w")

    def test_process_identity_detects_pid_reuse(self):
        from job_watcher.dashboard.inference_admission import process_identity, alive

        identity = process_identity(os.getpid())
        self.assertTrue(alive(identity))
        self.assertFalse(alive(dict(identity, start="different-process")))

    def test_spawned_client_inherits_kernel_gate_until_exit(self):
        from job_watcher.dashboard.inference_admission import model_turn, tracked_run

        with tempfile.TemporaryDirectory() as directory:
            with model_turn(Path(directory), "assistant", "test"):
                result = tracked_run(
                    ["python3", "-c", 'print("ok")'], capture_output=True, text=True, timeout=5
                )
                self.assertEqual(result.stdout.strip(), "ok")
            self.assertTrue((Path(directory) / "private/model-admission/state.json").exists())

    def test_dead_process_is_not_kept_alive_by_zombie_identity(self):
        from job_watcher.dashboard.inference_admission import process_identity
        from unittest.mock import patch
        from pathlib import Path

        original = Path.read_text

        def read(path, *args, **kwargs):
            if str(path).endswith("/99999/stat"):
                return "99999 (dead child) Z " + "0 " * 30
            return original(path, *args, **kwargs)

        with patch.object(Path, "read_text", read):
            self.assertIsNone(process_identity(99999))

    def test_waiting_stage_renews_lease_and_client_outlives_parent(self):
        import json
        import signal
        import subprocess
        import sys
        import time
        from job_watcher.dashboard.inference_admission import model_turn

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            code = """import sys
from pathlib import Path
from job_watcher.dashboard.inference_admission import model_turn, tracked_run
with model_turn(Path(sys.argv[1]), 'writer', 'synthetic'):
 tracked_run([sys.executable,'-c','import time; time.sleep(1.2)'],capture_output=True,text=True,timeout=5)
"""
            parent = subprocess.Popen(
                [sys.executable, "-c", code, str(root)],
                env={**os.environ, "PYTHONPATH": str(Path.cwd() / "src")},
            )
            try:
                deadline = time.monotonic() + 3
                state = root / "private/model-admission/state.json"
                while time.monotonic() < deadline:
                    if state.exists() and json.loads(state.read_text()).get("active", {}).get(
                        "client"
                    ):
                        break
                    time.sleep(0.02)
                else:
                    self.fail("synthetic client did not acquire admission")
                os.kill(parent.pid, signal.SIGKILL)
                parent.wait(timeout=2)
                renewed = []
                started = time.monotonic()
                with model_turn(root, "assistant", "next", heartbeat=lambda: renewed.append(True)):
                    self.assertGreater(time.monotonic() - started, 0.7)
                self.assertTrue(renewed)
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait()

    def test_group_descendant_keeps_admission_after_direct_client_exits(self):
        import sys
        import time
        from job_watcher.dashboard.inference_admission import model_turn, tracked_run

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            code = 'import subprocess,sys; subprocess.Popen([sys.executable,"-c","import time; time.sleep(1)"],close_fds=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); sys.exit(1)'
            with model_turn(root, "writer", "wrapper"):
                result = tracked_run(
                    [sys.executable, "-c", code], capture_output=True, text=True, timeout=5
                )
                self.assertEqual(result.returncode, 1)
            started = time.monotonic()
            with model_turn(root, "assistant", "next"):
                self.assertGreater(time.monotonic() - started, 0.7)
