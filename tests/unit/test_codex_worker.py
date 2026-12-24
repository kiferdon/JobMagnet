import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.unit.test_semantic import answer, item, options, profiles


class CodexWorkerTests(unittest.TestCase):
    def test_ambiguous_post_uses_structural_client_and_returns_original_offsets(self):
        from job_watcher.dashboard.codex_worker import run_once

        decision = {"classification": "single", "spans": [{"start": 0, "end": 5}]}
        calls = []

        def command(root, name, payload=None):
            if name == "codex-claim":
                return dict(
                    kind="post_triage",
                    token="t",
                    triage={"text": "a job"},
                    options=options().model_dump(mode="json"),
                )
            calls.append(payload)
            return {"completed": 1}

        class Client:
            def __init__(self, config):
                pass

            def segment_post(self, data):
                return decision, {"input_tokens": 10, "output_tokens": 5}

        self.assertTrue(run_once(Path(tempfile.mkdtemp()), command=command, client_factory=Client))
        self.assertEqual(calls[0]["response"], decision)

    def test_worker_returns_only_success_or_safe_error_to_owning_service(self):
        from job_watcher.dashboard.codex_worker import run_once

        calls = []

        def command(root, name, payload=None):
            calls.append((name, payload))
            if name == "codex-claim":
                return dict(
                    token="test-token",
                    items=[item()],
                    profiles=[p.model_dump(mode="json") for p in profiles()],
                    options=options().model_dump(mode="json"),
                )
            return {"completed": 1}

        class Client:
            def __init__(self, config):
                pass

            def evaluate(self, items, ps):
                return {"items": [answer()]}, {"input_tokens": 100}

        self.assertTrue(run_once(Path(tempfile.mkdtemp()), command=command, client_factory=Client))
        self.assertEqual(calls[-1][0], "codex-complete")
        self.assertEqual(calls[-1][1]["usage"]["input_tokens"], 100)

    def test_idle_worker_makes_no_model_call(self):
        from job_watcher.dashboard.codex_worker import run_once

        with patch("job_watcher.dashboard.codex_worker.CodexClient") as model:
            self.assertFalse(run_once(Path(tempfile.mkdtemp()), command=lambda *_: None))
            model.assert_not_called()

    def test_disabled_private_configuration_does_not_spawn_helper(self):
        from job_watcher.dashboard.worker_lifecycle import ensure_worker, worker_status

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertIsNone(ensure_worker(root))
            self.assertEqual(worker_status(root)["state"], "disabled")

    def test_forged_process_record_cannot_stop_another_process(self):
        from job_watcher.dashboard.worker_lifecycle import stop_worker

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "private/codex-worker"
            state.mkdir(parents=True)
            path = state / "process.json"
            path.write_text(json.dumps(dict(pid=1, instance="forged")))
            path.chmod(0o600)
            with patch("os.killpg") as kill:
                stop_worker(root)
                kill.assert_not_called()

    def test_stop_finishes_even_if_worker_ignores_graceful_shutdown(self):
        import subprocess
        from job_watcher.dashboard import worker_lifecycle as lifecycle

        child = unittest.mock.Mock()
        child.wait.side_effect = [subprocess.TimeoutExpired("worker", 5), 0]
        state = dict(pid=123456, instance="safe")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(lifecycle, "_state", return_value=state), patch("os.killpg") as kill:
                lifecycle._children[state["pid"]] = child
                lifecycle.stop_worker(root)
                self.assertEqual(kill.call_count, 2)
