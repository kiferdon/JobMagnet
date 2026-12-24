#!/usr/bin/env python3
"""Continue CLI sessions whose latest turn failed from exhausted Codex quota."""

import argparse
import fcntl
import json
import logging
import math
import os
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from pathlib import Path


LOG = logging.getLogger("codex-limit-watcher")
PROMPT = (
    "The Codex usage limit has reset. Continue the unfinished task from where it stopped. "
    "Review the conversation and current workspace first, preserve unrelated work, and follow "
    "the existing instructions and permissions. Stop when the original task is complete or "
    "requires my input."
)


class RpcError(RuntimeError):
    pass


class Rpc:
    """One local daemon connection; no turn subscriptions or automatic approvals."""

    def __init__(self, socket_path):
        from websockets.sync.client import unix_connect

        self.connection = unix_connect(
            str(socket_path),
            open_timeout=10,
            close_timeout=2,
            max_size=16 * 1024 * 1024,
            compression=None,
        )
        self.sequence = 0
        try:
            self.call(
                "initialize",
                {
                    "clientInfo": {"name": "codex_limit_watcher", "version": "1.0.0"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            self.connection.send(json.dumps({"method": "initialized"}))
        except Exception:
            self.close()
            raise

    def close(self):
        self.connection.close()

    def call(self, method, params=None):
        self.sequence += 1
        request = {"id": self.sequence, "method": method}
        if params is not None:
            request["params"] = params
        self.connection.send(json.dumps(request))
        deadline = time.monotonic() + 30
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for {method}")
            message = json.loads(self.connection.recv(timeout=remaining))
            if message.get("id") != self.sequence:
                # Never answer approval requests or act on conversation notifications.
                continue
            if "error" in message:
                # Error strings can contain conversation content. Only log the RPC code.
                raise RpcError(f"{method}: RPC error {message['error'].get('code')}")
            return message["result"]


def quota_available(response):
    """Require positive evidence that every reported quota bucket is usable."""
    if response.get("ordinaryUsageAllowed") is False:
        return False
    buckets = list((response.get("rateLimitsByLimitId") or {}).values())
    if response.get("rateLimits"):
        buckets.append(response["rateLimits"])
    if not buckets:
        return False
    for bucket in buckets:
        if bucket.get("rateLimitReachedType") or bucket.get("spendControlReached"):
            return False
        windows = [bucket[k] for k in ("primary", "secondary") if bucket.get(k)]
        if not windows:
            return False
        for window in windows:
            used = window.get("usedPercent")
            if isinstance(used, bool) or not isinstance(used, (int, float)):
                return False
            if not math.isfinite(used) or not 0 <= used < 100:
                return False
    return True


def eligible_thread(thread):
    return (
        (thread.get("source") == "cli" or thread.get("originator") == "codex-tui")
        and not thread.get("parentThreadId")
        and thread.get("status", {}).get("type") in {"idle", "notLoaded", "systemError"}
    )


def quota_failed(turn):
    return (
        turn.get("status") == "failed"
        and (turn.get("error") or {}).get("codexErrorInfo") == "usageLimitExceeded"
    )


class Watcher:
    def __init__(self, rpc, state_path, dispatch, dry_run=False):
        self.rpc = rpc
        self.state_path = Path(state_path)
        self.dispatch = dispatch
        self.dry_run = dry_run
        self.state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(self.database()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS attempts (
                thread_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                attempted_at REAL NOT NULL, status TEXT NOT NULL,
                PRIMARY KEY (thread_id, turn_id))""")
            db.commit()
        self.state_path.chmod(0o600)

    def database(self):
        return sqlite3.connect(self.state_path, timeout=10)

    def latest_turn(self, thread_id):
        turns = self.rpc(
            "thread/turns/list",
            {
                "threadId": thread_id,
                "limit": 1,
                "sortDirection": "desc",
                "itemsView": "notLoaded",
            },
        )["data"]
        return turns[0] if turns else {}

    def attempted(self, thread_id, turn_id, now):
        with closing(self.database()) as db:
            return (
                db.execute(
                    "SELECT 1 FROM attempts WHERE thread_id=? AND (turn_id=? OR attempted_at>?)",
                    (thread_id, turn_id, now - 300),
                ).fetchone()
                is not None
            )

    def claim(self, thread_id, turn_id, now):
        with closing(self.database()) as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO attempts VALUES (?, ?, ?, 'dispatching')",
                (thread_id, turn_id, now),
            )
            db.commit()
            return cursor.rowcount == 1

    def record(self, thread_id, turn_id, status):
        with closing(self.database()) as db:
            db.execute(
                "UPDATE attempts SET status=? WHERE thread_id=? AND turn_id=?",
                (status, thread_id, turn_id),
            )
            db.commit()

    def scan(self, now):
        quota = self.rpc("account/rateLimits/read", None)
        if not quota_available(quota):
            resets = []
            buckets = list((quota.get("rateLimitsByLimitId") or {}).values())
            buckets.append(quota.get("rateLimits") or {})
            for bucket in buckets:
                for key in ("primary", "secondary"):
                    window = bucket.get(key) or {}
                    if window.get("usedPercent", 0) >= 100 and window.get("resetsAt"):
                        resets.append(window["resetsAt"])
            reset = (
                time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(max(resets)))
                if resets
                else "unknown"
            )
            LOG.info("Waiting for available quota; latest exhausted window resets at %s", reset)
            return 0
        sent = 0
        scanned = 0
        cursor = None
        seen_cursors = set()
        while True:
            params = {
                "limit": 100,
                "sortKey": "updated_at",
                "sortDirection": "desc",
                "sourceKinds": ["cli", "vscode"],
                "archived": False,
            }
            if cursor:
                params["cursor"] = cursor
            page = self.rpc("thread/list", params)
            for thread in page["data"]:
                scanned += 1
                if not eligible_thread(thread):
                    continue
                thread_id = thread["id"]
                try:
                    turn = self.latest_turn(thread_id)
                    if not quota_failed(turn) or self.attempted(thread_id, turn["id"], now):
                        continue
                    if not quota_available(self.rpc("account/rateLimits/read", None)):
                        return sent
                    latest = self.latest_turn(thread_id)
                    fresh = self.rpc("thread/read", {"threadId": thread_id})["thread"]
                    if not eligible_thread(fresh) or latest.get("id") != turn["id"]:
                        continue
                    if not quota_failed(latest):
                        continue
                    if self.dry_run:
                        LOG.info("Would continue session %s, turn %s", thread_id, turn["id"])
                        sent += 1
                        continue
                    if not self.claim(thread_id, turn["id"], now):
                        continue
                    try:
                        self.dispatch(fresh)
                    except Exception as exc:
                        self.record(thread_id, turn["id"], "uncertain")
                        LOG.warning(
                            "Session %s: dispatch outcome uncertain (%s); will not resend "
                            "this turn automatically",
                            thread_id,
                            type(exc).__name__,
                        )
                        continue
                    self.record(thread_id, turn["id"], "queued")
                    LOG.info("Queued continuation for session %s", thread_id)
                    sent += 1
                except RpcError as exc:
                    LOG.warning("Skipping session %s: %s", thread_id, exc)
            cursor = page.get("nextCursor")
            if not cursor:
                break
            if cursor in seen_cursors:
                raise RpcError("thread/list repeated a pagination cursor")
            seen_cursors.add(cursor)
        LOG.info(
            "Scanned %d CLI sessions; %s %d continuation(s)",
            scanned,
            "would queue" if self.dry_run else "queued",
            sent,
        )
        return sent


def queue_continuation(codex, socket_path, thread):
    result = subprocess.run(
        [
            codex,
            "queue",
            "--remote",
            f"unix://{socket_path}",
            "--thread",
            thread["id"],
            "--message",
            PROMPT,
            "--resume",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=45,
    )
    if result.returncode:
        LOG.warning(
            "Session %s: codex queue exited with status %d", thread["id"], result.returncode
        )
        raise RuntimeError(f"codex queue exited {result.returncode}")
    if "warning" in (result.stdout + result.stderr).lower():
        LOG.warning(
            "Session %s: message queued, but CLI reported a warning; check its tab "
            "if work does not resume. No duplicate will be queued.",
            thread["id"],
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    parser.add_argument(
        "--socket", type=Path, default=codex_home / "app-server-control/app-server-control.sock"
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
        / "codex-limit-watcher/state.sqlite3",
    )
    parser.add_argument("--codex", default=shutil.which("codex"))
    parser.add_argument(
        "--interval", type=float, default=60, help="Seconds between checks (default: 60)"
    )
    parser.add_argument("--once", action="store_true", help="Check once, then exit")
    parser.add_argument("--dry-run", action="store_true", help="Report without queueing work")
    args = parser.parse_args(argv)
    if not math.isfinite(args.interval) or args.interval < 10:
        parser.error("--interval must be finite and at least 10 seconds")
    if not args.codex:
        parser.error("codex not found; supply --codex /absolute/path/to/codex")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.umask(0o077)
    stopped = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stopped.set())
    args.state.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with args.state.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            LOG.error("Another watcher is using this state file")
            return 1
        LOG.info(
            "Watching all quota-stopped CLI sessions; interval %.0fs; dry run %s",
            args.interval,
            args.dry_run,
        )
        while not stopped.is_set():
            try:
                with closing(Rpc(args.socket)) as rpc:
                    watcher = Watcher(
                        rpc.call,
                        args.state,
                        lambda t: queue_continuation(args.codex, args.socket, t),
                        dry_run=args.dry_run,
                    )
                    watcher.scan(time.time())
            except Exception as exc:
                LOG.warning("Check failed (%s); will retry on next check", type(exc).__name__)
                if args.once:
                    return 1
            if args.once:
                return 0
            stopped.wait(args.interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
