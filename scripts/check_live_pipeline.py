"""Synthetic acceptance by default; live observation requires explicit reviewed setup."""

from pathlib import Path
import sys

import argparse
from datetime import UTC, datetime
import json
import os
import subprocess
import time
import unittest

from job_watcher.config_live import load_live_config

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def synthetic():
    if (
        os.environ.get("JOB_WATCHER_TEST_ISOLATED") != "1"
        or not os.environ.get("JOB_WATCHER_TEST_ADMIN_DSN")
        or not os.environ.get("JOB_WATCHER_TEST_BROKER_URL")
    ):
        print(
            json.dumps(
                {"checks": "unverified", "reason": "isolated real PostgreSQL/RabbitMQ are required"}
            )
        )
        return 2
    from tests.integration.test_live_pipeline import LivePipelineTests

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(LivePipelineTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() and result.testsRun and not result.skipped else 1


def live_smoke(args):
    config = load_live_config(args.config)
    if (
        not config.reader_enabled
        or not config.notifications_enabled
        or not (config.session_directory / "reader.session").exists()
        or not any(s.enabled and s.peer_id and s.peer_id < 0 for s in config.sources)
        or not any(s.enabled and s.peer_id and s.peer_id > 0 for s in config.sources)
    ):
        print(
            json.dumps(
                {
                    "live_checks": "unverified",
                    "reason": "reviewed activation, authorization, channel and bot sources are required",
                }
            )
        )
        return 2
    from job_watcher.telegram_bot.policy import NotificationPolicy, next_allowed_send

    now = datetime.now(UTC)
    eligible = next_allowed_send(
        now, NotificationPolicy(timezone=config.timezone, quiet_hours=config.quiet_hours)
    )
    if eligible is not None and eligible > now:
        print(
            json.dumps(
                {
                    "live_checks": "unverified",
                    "reason": "alerts are in quiet hours",
                    "next_eligible_at": eligible.isoformat(),
                }
            )
        )
        return 2
    prefix = [
        "docker",
        "compose",
        "-f",
        str(ROOT / "compose.yaml"),
        "-f",
        str(ROOT / "docker" / "compose.live.yaml"),
    ]
    if args.project:
        prefix += ["-p", args.project]

    def status(service):
        result = subprocess.run(
            prefix + ["exec", "-T", service, "python", "-m", "job_watcher", service, "status"],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=ROOT,
        )
        if result.returncode:
            raise RuntimeError("owning service status unavailable")
        return json.loads(result.stdout)

    baseline = {
        item["correlation_id"] for item in status("telegram-reader").get("recent_publications", [])
    }
    source_map = {
        source.id: ("channel" if source.peer_id < 0 else "bot")
        for source in config.sources
        if source.enabled
    }
    coverage = set()
    seen = set()
    deadline = time.monotonic() + args.wait_seconds
    while time.monotonic() < deadline:
        reader = status("telegram-reader")
        bot = status("telegram-bot")
        fresh = [
            item
            for item in reader.get("recent_publications", [])
            if item["correlation_id"] not in baseline
        ]
        for item in fresh:
            if item["source_id"] in source_map:
                coverage.add(source_map[item["source_id"]])
                seen.add(item["correlation_id"])
        confirmed = [
            item for item in bot.get("confirmed_alerts", []) if item["correlation_id"] in seen
        ]
        if {"channel", "bot"} <= coverage and confirmed:
            print(
                json.dumps(
                    {
                        "live_checks": "passed",
                        "source_kinds": sorted(coverage),
                        "new_publications": len(seen),
                        "confirmed_alert_samples": confirmed,
                        "quality_and_p95_target": "not accepted by this small smoke sample",
                    }
                )
            )
            return 0
        time.sleep(2)
    print(
        json.dumps(
            {
                "live_checks": "unverified",
                "source_kinds_seen": sorted(coverage),
                "reason": "required fresh source-to-alert flow was not observed within the window",
            }
        )
    )
    return 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live-smoke", action="store_true")
    mode.add_argument("--recovery-setup")
    mode.add_argument("--recovery-finish")
    parser.add_argument("--config", type=Path, default=Path("config/live.local.json"))
    parser.add_argument("--project")
    parser.add_argument("--wait-seconds", type=int, default=180)
    args = parser.parse_args(argv)
    try:
        if not 1 <= args.wait_seconds <= 1800:
            raise ValueError("invalid observation window")
        if args.live_smoke:
            return live_smoke(args)
        if args.recovery_setup or args.recovery_finish:
            from scripts.live_recovery import RecoveryScenario

            scenario = RecoveryScenario(args.recovery_setup or args.recovery_finish)
            result = scenario.setup() if args.recovery_setup else scenario.finish()
            print(json.dumps(result))
            return 0
        return synthetic()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(json.dumps({"checks": "failed", "error_code": type(error).__name__}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
