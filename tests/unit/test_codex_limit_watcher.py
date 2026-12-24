"""Checks that automatic continuation cannot select unrelated stopped work."""

import importlib.util
import json
import sys
import tempfile
import threading
import unittest
from copy import deepcopy
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "codex_limit_watcher.py"


def load_watcher():
    spec = importlib.util.spec_from_file_location("codex_limit_watcher", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def limits(primary=10, secondary=20):
    return {
        "rateLimits": {
            "primary": {"usedPercent": primary, "resetsAt": 100},
            "secondary": {"usedPercent": secondary, "resetsAt": 900},
        }
    }


class Daemon:
    def __init__(self):
        self.quota = limits()
        self.thread = {
            "id": "session-1",
            "cwd": "/tmp/project",
            "source": "cli",
            "status": {"type": "idle"},
            "modelProvider": "openai",
        }
        self.turn = {
            "id": "turn-1",
            "status": "failed",
            "items": [],
            "error": {"message": "Usage exhausted", "codexErrorInfo": "usageLimitExceeded"},
        }
        self.recheck_turn = None
        self.turn_reads = 0
        self.pages = [[self.thread]]

    def rpc(self, method, params):
        if method == "account/rateLimits/read":
            return deepcopy(self.quota)
        if method == "thread/list":
            page = int(params.get("cursor") or 0)
            return {
                "data": deepcopy(self.pages[page]),
                "nextCursor": str(page + 1) if page + 1 < len(self.pages) else None,
            }
        if method == "thread/read":
            return {"thread": deepcopy(self.thread)}
        if method == "thread/turns/list":
            self.turn_reads += 1
            turn = self.recheck_turn if self.turn_reads > 1 and self.recheck_turn else self.turn
            return {"data": [deepcopy(turn)], "nextCursor": None}
        raise AssertionError(method)


class QuotaTests(unittest.TestCase):
    def test_unknown_and_malformed_usage_never_allows_resume(self):
        module = load_watcher()
        for used in [None, True, "0", -1, float("nan"), float("inf")]:
            with self.subTest(used=used):
                self.assertFalse(module.quota_available(limits(used)))

    def test_account_denial_blocks_even_when_windows_look_available(self):
        quota = limits()
        quota["ordinaryUsageAllowed"] = False
        self.assertFalse(load_watcher().quota_available(quota))

    def test_requires_fresh_available_windows(self):
        module = load_watcher()
        for quota, expected in [
            (limits(), True),
            (limits(100, 10), False),
            (limits(5, 100), False),
            ({}, False),
            ({"rateLimits": {}}, False),
        ]:
            with self.subTest(quota=quota):
                self.assertEqual(module.quota_available(quota), expected)

    def test_secondary_buckets_and_explicit_blocks(self):
        module = load_watcher()
        for flag in ["rateLimitReachedType", "spendControlReached"]:
            quota = limits()
            quota["rateLimits"][flag] = True
            self.assertFalse(module.quota_available(quota))
        quota = limits()
        quota["rateLimitsByLimitId"] = {"other": limits(100)["rateLimits"]}
        self.assertFalse(module.quota_available(quota))


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.module = load_watcher()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.sqlite3"
        self.daemon = Daemon()
        self.sent = []

    def watcher(self, dispatch=None, dry_run=False):
        return self.module.Watcher(
            self.daemon.rpc, self.path, dispatch or self.sent.append, dry_run=dry_run
        )

    def test_resumes_once_across_process_restarts(self):
        self.assertEqual(self.watcher().scan(1000), 1)
        self.assertEqual(self.watcher().scan(2000), 0)
        self.assertEqual([t["id"] for t in self.sent], ["session-1"])

    def test_current_tui_sessions_use_vscode_source_and_codex_tui_originator(self):
        self.daemon.thread.update(source="vscode", originator="codex-tui")
        self.assertEqual(self.watcher().scan(1000), 1)

    def test_editor_sessions_are_excluded(self):
        self.daemon.thread.update(source="vscode", originator="codex_vscode")
        self.assertEqual(self.watcher().scan(1000), 0)

    def test_no_retry_until_all_windows_available(self):
        self.daemon.quota = limits(5, 100)
        self.assertEqual(self.watcher().scan(1000), 0)
        self.assertEqual(self.sent, [])
        self.daemon.quota = limits()
        self.assertEqual(self.watcher().scan(1100), 1)

    def test_only_usage_failed_turns_qualify(self):
        for status, error in [
            ("completed", None),
            ("interrupted", "usageLimitExceeded"),
            ("failed", "unauthorized"),
            ("failed", "sessionBudgetExceeded"),
            ("inProgress", None),
        ]:
            with self.subTest(status=status, error=error):
                self.daemon.turn.update(status=status, error={"codexErrorInfo": error})
                self.assertEqual(self.watcher().scan(1000), 0)
        self.assertEqual(self.sent, [])

    def test_active_and_non_cli_sessions_are_excluded(self):
        for changes in [
            {"status": {"type": "active", "activeFlags": ["waitingOnApproval"]}},
            {"source": "exec"},
            {"parentThreadId": "parent"},
        ]:
            with self.subTest(changes=changes):
                original = deepcopy(self.daemon.thread)
                self.daemon.thread.update(changes)
                self.assertEqual(self.watcher().scan(1000), 0)
                self.daemon.thread.clear()
                self.daemon.thread.update(original)
        self.assertEqual(self.sent, [])

    def test_latest_turn_is_rechecked_before_dispatch(self):
        self.daemon.recheck_turn = {"id": "new-turn", "status": "completed", "error": None}
        self.assertEqual(self.watcher().scan(1000), 0)
        self.assertEqual(self.sent, [])

    def test_session_resumed_during_quota_refresh_is_not_dispatched(self):
        quota_reads = 0

        def rpc(method, params):
            nonlocal quota_reads
            if method == "account/rateLimits/read":
                quota_reads += 1
                if quota_reads == 2:
                    self.daemon.thread["status"] = {
                        "type": "active",
                        "activeFlags": ["waitingOnApproval"],
                    }
            return self.daemon.rpc(method, params)

        watcher = self.module.Watcher(rpc, self.path, self.sent.append)
        self.assertEqual(watcher.scan(1000), 0)
        self.assertEqual(self.sent, [])

    def test_paginates_sessions(self):
        self.daemon.pages = [[], [self.daemon.thread]]
        self.assertEqual(self.watcher().scan(1000), 1)

    def test_ambiguous_dispatch_does_not_duplicate(self):
        def dispatch(thread):
            self.sent.append(thread)
            raise OSError("connection failed after possibly queueing")

        with self.assertLogs(level="WARNING"):
            self.assertEqual(self.watcher(dispatch).scan(1000), 0)
        self.assertEqual(self.watcher().scan(2000), 0)
        self.assertEqual(len(self.sent), 1)

    def test_dry_run_does_not_claim_or_send(self):
        self.assertEqual(self.watcher(dry_run=True).scan(1000), 1)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.watcher().scan(1100), 1)

    def test_new_quota_failure_waits_for_cooldown(self):
        self.assertEqual(self.watcher().scan(1000), 1)
        self.daemon.turn["id"] = "turn-2"
        self.assertEqual(self.watcher().scan(1010), 0)
        self.assertEqual(self.watcher().scan(1400), 1)


class DispatchTests(unittest.TestCase):
    def test_queue_targets_exact_session_and_preserves_permission_flags(self):
        module = load_watcher()
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "args.json"
            executable = Path(directory) / "fake-codex"
            executable.write_text(
                f"#!{sys.executable}\nimport json, sys\n"
                f"with open({str(output)!r}, 'w') as f: json.dump(sys.argv[1:], f)\n"
                "print('Warning: queued but resume unavailable', file=sys.stderr)\n"
            )
            executable.chmod(0o700)
            with self.assertLogs(level="WARNING") as logs:
                module.queue_continuation(
                    str(executable),
                    "/tmp/test socket",
                    {"id": "exact-session-uuid", "cwd": "/tmp/project with spaces"},
                )
            args = json.loads(output.read_text())
            self.assertEqual(
                args[:5],
                ["queue", "--remote", "unix:///tmp/test socket", "--thread", "exact-session-uuid"],
            )
            self.assertEqual(args[-1], "--resume")
            self.assertNotIn("-C", args)
            self.assertNotIn("--cd", args)
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", args)
            self.assertIn("message queued", logs.output[0])

    def test_nonzero_queue_exit_is_not_success(self):
        module = load_watcher()
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "fake-codex"
            executable.write_text(f"#!{sys.executable}\nraise SystemExit(7)\n")
            executable.chmod(0o700)
            with self.assertRaisesRegex(RuntimeError, "exited 7"):
                module.queue_continuation(
                    str(executable), "/tmp/socket", {"id": "session", "cwd": "/tmp"}
                )


@unittest.skipUnless(importlib.util.find_spec("websockets"), "watcher venv supplies websockets")
class TransportTests(unittest.TestCase):
    def test_rpc_over_unix_websocket_handles_notifications_and_sanitizes_errors(self):
        from websockets.sync.server import unix_serve

        module = load_watcher()
        received = []

        def handler(connection):
            for raw in connection:
                message = json.loads(raw)
                received.append(message)
                if message["method"] == "initialized":
                    continue
                connection.send(json.dumps({"method": "unrelated/notification", "params": {}}))
                reply = {"id": message["id"]}
                if message["method"] == "account/rateLimits/read":
                    reply["result"] = limits()
                elif message["method"] == "thread/read":
                    reply["error"] = {"code": -32600, "message": "SECRET CONVERSATION TEXT"}
                else:
                    reply["result"] = {}
                connection.send(json.dumps(reply))

        with tempfile.TemporaryDirectory() as directory:
            socket_path = str(Path(directory) / "daemon.sock")
            with unix_serve(handler, socket_path) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    rpc = module.Rpc(socket_path)
                    try:
                        self.assertTrue(module.quota_available(rpc.call("account/rateLimits/read")))
                        with self.assertRaises(module.RpcError) as error:
                            rpc.call("thread/read", {"threadId": "example"})
                        self.assertIn("-32600", str(error.exception))
                        self.assertNotIn("SECRET", str(error.exception))
                    finally:
                        rpc.close()
                finally:
                    server.shutdown()
                    thread.join(timeout=5)
            self.assertEqual(received[0]["method"], "initialize")
            self.assertEqual(received[1]["method"], "initialized")


if __name__ == "__main__":
    unittest.main()
