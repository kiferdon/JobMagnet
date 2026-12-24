import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from job_watcher.cli import main
from tests.helpers import config_data


class CliTests(unittest.TestCase):
    def test_default_config_is_private_installation_config(self):
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("job_watcher.cli.load_config", side_effect=ValueError("unconfigured")) as load,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(["matcher", "status"]), 2)
        self.assertEqual(load.call_args.args[0], Path("config/live.local.json"))

    def test_matcher_rejects_reader_submit_command(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["matcher", "submit", "fixture.json"]), 2)

    def test_bot_has_no_owner_override(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["telegram-bot", "messages", "--owner", "other"]), 2)

    def test_invalid_fixture_is_rejected_without_echoing_its_contents(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config.json").write_text(json.dumps(config_data()))
            (root / "fixture.json").write_text('{"secret": "CANARY_PRIVATE_BODY"}')
            errors = io.StringIO()
            env = {
                "JOB_WATCHER_CONFIG": str(root / "config.json"),
                "JOB_WATCHER_DATABASE_DSN": "postgresql://unused",
                "JOB_WATCHER_BROKER_URL": "amqp://unused/",
            }
            with patch.dict("os.environ", env), contextlib.redirect_stderr(errors):
                self.assertEqual(main(["telegram-reader", "submit", str(root / "fixture.json")]), 2)
            self.assertNotIn("CANARY_PRIVATE_BODY", errors.getvalue())

    def test_writer_file_commands_run_on_the_host_without_service_credentials(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as directory:
            templates = Path(directory) / "templates"
            templates.mkdir()
            config = SimpleNamespace(writer=SimpleNamespace(template_directory=templates))
            output = io.StringIO()
            with (
                patch.dict("os.environ", {}, clear=True),
                patch("job_watcher.cli.load_config", return_value=config),
                patch("job_watcher.cli.service_settings", side_effect=AssertionError) as settings,
                contextlib.redirect_stdout(output),
            ):
                self.assertEqual(main(["application-writer", "templates"]), 0)
            self.assertEqual(json.loads(output.getvalue()), [])
            settings.assert_not_called()


class ReplayRetrievalCliTests(unittest.TestCase):
    """`matcher replay-retrieval` is dry-run by default and bounded per run."""

    def run_cli(self, *args, manifest=None):
        from contextlib import nullcontext
        from types import SimpleNamespace

        config = SimpleNamespace(
            content=SimpleNamespace(enabled=True, extraction_fingerprint="synthetic-v2")
        )
        conn = SimpleNamespace(execute=lambda *a, **k: None)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            path.write_text(json.dumps(manifest or {"kind": "x"}))
            out, err = io.StringIO(), io.StringIO()
            with (
                patch("job_watcher.cli.load_config", return_value=config),
                patch(
                    "job_watcher.cli.service_settings", return_value=SimpleNamespace(database=None)
                ),
                patch("job_watcher.cli.transaction", return_value=nullcontext(conn)),
                patch(
                    "job_watcher.matcher.retrieval_replay.plan_retrieval_replay",
                    return_value={"mode": "dry_run", "entries": []},
                ) as plan,
                patch(
                    "job_watcher.matcher.retrieval_replay.apply_retrieval_replay",
                    return_value={"mode": "apply", "applied": []},
                ) as apply,
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                code = main(["matcher", "replay-retrieval", "--manifest", str(path), *args])
        return code, plan, apply, out.getvalue()

    def test_default_is_dry_run_with_limit_fifty(self):
        code, plan, apply, out = self.run_cli()
        self.assertEqual(code, 0)
        self.assertTrue(plan.called)
        self.assertFalse(apply.called)
        self.assertEqual(plan.call_args.kwargs["limit"], 50)
        self.assertEqual(json.loads(out)["mode"], "dry_run")

    def test_apply_is_explicit_and_receives_deployed_version(self):
        code, plan, apply, _ = self.run_cli("--apply", "--limit", "200")
        self.assertEqual(code, 0)
        self.assertFalse(plan.called)
        self.assertEqual(apply.call_args.kwargs["limit"], 200)
        self.assertEqual(apply.call_args.kwargs["current_extraction_version"], "synthetic-v2")

    def test_limits_and_conflicting_modes_are_rejected(self):
        for args in [("--limit", "0"), ("--limit", "201"), ("--apply", "--dry-run")]:
            with self.subTest(args=args):
                code, plan, apply, _ = self.run_cli(*args)
                self.assertEqual(code, 2)
                self.assertFalse(plan.called or apply.called)

    def test_only_matcher_offers_replay_retrieval(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["telegram-bot", "replay-retrieval", "--manifest", "m.json"]), 2)
