from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class RuntimeHealthTests(unittest.TestCase):
    def test_matching_fingerprints_do_not_hide_failed_workers(self):
        from job_watcher.assistant.context import ProjectBridge

        with tempfile.TemporaryDirectory() as name:
            bridge = ProjectBridge(Path(name))
            bridge.running_images = lambda _: {"matcher": "sha256:fake"}
            bridge.invoke = lambda *args: {
                "loaded_config_sha256": "expected",
                "runtime_health": {"healthy": False},
            }
            with patch("time.monotonic", side_effect=[0, 31]):
                self.assertFalse(bridge.verify({"matcher": "expected"}, {"matcher": "sha256:fake"}))
