import io
import json
import os
import subprocess
import sys
from threading import Thread
import time
import unittest
from unittest.mock import patch

from job_watcher.config import SERVICES
from job_watcher.exec_session import SessionClosed, SessionPool, compose_pool, serve

# A synthetic in-process session: the real serve() loop with a fake CLI that reports
# what it received, writes stray bytes to fd 1 and can sleep or fail on request.
FAKE_SERVER = """
import json, os, sys, time
from job_watcher.exec_session import serve

def dispatch(argv):
    os.write(1, b"stray fd output\\n")
    print("stray", file=sys.__stdout__, flush=True)
    if argv[1] == "sleep":
        time.sleep(float(argv[2]))
    print(json.dumps({"argv": argv, "stdin": sys.stdin.read(), "pid": os.getpid()}))
    return 3 if argv[1] == "fail" else 0

serve("matcher", dispatch=dispatch)
"""


def fake_pool(**options):
    options.setdefault("reap_interval", 0)
    return SessionPool(lambda service: [sys.executable, "-c", FAKE_SERVER], **options)


def decoded(result):
    code, output = result
    return code, json.loads(output)


class ServeProtocolTest(unittest.TestCase):
    def run_serve(self, *requests, dispatch):
        lines = io.StringIO("".join(json.dumps(r) + "\n" for r in requests) + "not json\n")
        responses = io.StringIO()
        self.assertEqual(
            serve("matcher", requests=lines, responses=responses, dispatch=dispatch), 0
        )
        return [json.loads(line) for line in responses.getvalue().splitlines()]

    def test_runs_cli_with_request_stdin_and_captured_stdout(self):
        seen = []

        def dispatch(argv):
            seen.append(argv)
            print(json.dumps({"stdin": sys.stdin.read()}))
            return 0

        saved = sys.stdin, sys.stdout
        answers = self.run_serve(
            {"id": 1, "args": ["codex-complete"], "stdin": '{"token": "t"}'},
            {"id": 2, "args": ["codex-claim"]},
            dispatch=dispatch,
        )
        self.assertEqual((sys.stdin, sys.stdout), saved)
        self.assertEqual(seen, [["matcher", "codex-complete"], ["matcher", "codex-claim"]])
        self.assertEqual(
            answers[0], {"id": 1, "code": 0, "stdout": '{"stdin": "{\\"token\\": \\"t\\"}"}\n'}
        )
        self.assertEqual(json.loads(answers[1]["stdout"]), {"stdin": ""})
        self.assertEqual(answers[2], {"id": None, "code": 2, "stdout": ""})

    def test_refuses_long_running_and_malformed_requests_without_dispatch(self):
        def dispatch(argv):
            raise AssertionError("must not dispatch")

        answers = self.run_serve(
            *(
                {"id": n, "args": [command]}
                for n, command in enumerate(["run", "authorize", "render-gateway", "exec-session"])
            ),
            {"id": 7, "args": []},
            {"id": 8, "args": ["status", 1]},
            {"id": "9", "args": ["status"]},
            {"id": 10, "args": ["status"], "stdin": {"no": "dict"}},
            dispatch=dispatch,
        )
        self.assertEqual({a["code"] for a in answers}, {2})
        self.assertEqual([a["id"] for a in answers[:4]], [0, 1, 2, 3])

    def test_exit_codes_and_crashes_become_response_codes(self):
        def dispatch(argv):
            if argv[1] == "exit":
                raise SystemExit(4)
            if argv[1] == "crash":
                raise RuntimeError("boom")
            return None

        answers = self.run_serve(
            {"id": 1, "args": ["exit"]},
            {"id": 2, "args": ["crash"]},
            {"id": 3, "args": ["status"]},
            dispatch=dispatch,
        )
        self.assertEqual([a["code"] for a in answers[:3]], [4, 1, 0])


class SessionPoolTest(unittest.TestCase):
    def setUp(self):
        self.pool = fake_pool()
        self.addCleanup(self.pool.close)

    def test_reuses_one_warm_process_across_calls(self):
        first = decoded(self.pool.call("matcher", ["codex-claim"]))
        second = decoded(self.pool.call("matcher", ["codex-complete"], '{"token": "t"}'))
        self.assertEqual(first[0], 0)
        self.assertEqual(first[1]["argv"], ["matcher", "codex-claim"])
        self.assertEqual(second[1]["stdin"], '{"token": "t"}')
        self.assertEqual(first[1]["pid"], second[1]["pid"])

    def test_stray_fd_output_does_not_corrupt_responses(self):
        for _ in range(3):
            self.assertEqual(decoded(self.pool.call("matcher", ["status"]))[0], 0)

    def test_nonzero_exit_is_returned_and_session_kept(self):
        code, failed = decoded(self.pool.call("matcher", ["fail"]))
        self.assertEqual(code, 3)
        self.assertEqual(decoded(self.pool.call("matcher", ["status"]))[1]["pid"], failed["pid"])

    def test_timeout_drops_the_session_and_next_call_starts_fresh(self):
        before = decoded(self.pool.call("matcher", ["status"]))[1]["pid"]
        with self.assertRaises(subprocess.TimeoutExpired):
            self.pool.call("matcher", ["sleep", "5"], timeout=0.5)
        after = decoded(self.pool.call("matcher", ["status"]))[1]["pid"]
        self.assertNotEqual(before, after)

    def test_session_found_dead_before_sending_is_replaced(self):
        pid = decoded(self.pool.call("matcher", ["status"]))[1]["pid"]
        os.kill(pid, 9)
        deadline = time.monotonic() + 5
        while self.pool.idle["matcher"][0].alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertNotEqual(decoded(self.pool.call("matcher", ["status"]))[1]["pid"], pid)

    def test_session_dying_mid_request_fails_that_call_without_retry(self):
        pid = decoded(self.pool.call("matcher", ["status"]))[1]["pid"]
        Thread(target=lambda: (time.sleep(0.5), os.kill(pid, 9)), daemon=True).start()
        with self.assertRaises(SessionClosed):
            self.pool.call("matcher", ["sleep", "5"], timeout=10)
        self.assertEqual(self.pool.idle["matcher"], [])

    def test_concurrent_callers_never_share_a_busy_session(self):
        results = []
        worker = Thread(
            target=lambda: results.append(decoded(self.pool.call("matcher", ["sleep", "1"])))
        )
        worker.start()
        time.sleep(0.3)
        other = decoded(self.pool.call("matcher", ["status"]))[1]["pid"]
        worker.join()
        self.assertNotEqual(results[0][1]["pid"], other)

    def test_sessions_are_recycled_after_max_requests_and_idle_timeout(self):
        pool = fake_pool(max_requests=2, idle_timeout=0.4)
        self.addCleanup(pool.close)
        pids = [decoded(pool.call("matcher", ["status"]))[1]["pid"] for _ in range(3)]
        self.assertEqual(pids[0], pids[1])
        self.assertNotEqual(pids[1], pids[2])
        time.sleep(0.5)
        pool.reap()
        self.assertEqual(pool.idle["matcher"], [])

    def test_closed_pool_refuses_new_calls(self):
        self.pool.call("matcher", ["status"])
        self.pool.close()
        with self.assertRaises(SessionClosed):
            self.pool.call("matcher", ["status"])


class ComposePoolTest(unittest.TestCase):
    def test_compose_sessions_exec_the_service_cli_and_reject_unknown_services(self):
        pool = compose_pool(["docker", "compose", "-p", "jwtest-000000000000"], "/nonexistent")
        self.assertIs(
            pool, compose_pool(["docker", "compose", "-p", "jwtest-000000000000"], "/nonexistent")
        )
        self.assertEqual(
            pool.command_for("telegram-bot")[-8:],
            [
                "exec",
                "-T",
                "telegram-bot",
                "python",
                "-m",
                "job_watcher",
                "telegram-bot",
                "exec-session",
            ],
        )
        with self.assertRaises(ValueError):
            pool.command_for("postgres")

    def test_every_service_cli_offers_exec_session(self):
        from job_watcher import cli

        for service in SERVICES:
            name = service.replace("_", "-")
            with patch("job_watcher.exec_session.serve", return_value=0) as session:
                self.assertEqual(cli.main([name, "exec-session"]), 0)
            session.assert_called_once_with(name)


if __name__ == "__main__":
    unittest.main()
