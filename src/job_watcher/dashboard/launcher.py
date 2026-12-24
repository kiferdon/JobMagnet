"""Public local launcher and identity-checked dashboard process lifecycle."""

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import time
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4
import webbrowser

from .provider import APPS, ComposeProvider
from .status import format_status

_children = {}


def directory(root):
    path = Path(root).resolve() / "private/dashboard"
    if path.is_symlink():
        raise ValueError("Unsafe dashboard directory")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


@contextmanager
def _lock(root):
    path = directory(root) / "launcher.lock"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _state(root):
    path = directory(root) / "process.json"
    if not path.exists():
        return None
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError("Unsafe process record")
    try:
        data = json.loads(path.read_text())
        pid = data["pid"]
        if type(pid) is not int or pid <= 1:
            return None
        command = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
        values = [value.decode() for value in command if value]
        if "job_watcher.dashboard.server" not in values:
            return None
        if str(Path(root).resolve()) not in values or data["instance"] not in values:
            return None
        return data
    except (OSError, ValueError, KeyError, UnicodeError):
        return None


def _health(port, instance):
    try:
        # Loopback readiness checks must stay local even with a shell HTTP proxy.
        opener = build_opener(ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/health", timeout=0.5) as response:
            data = json.load(response)
        return data.get("application") == "JobMagnique" and data.get("instance") == instance
    except (OSError, ValueError):
        return False


def ensure_dashboard(root, port=8787):
    root = Path(root).resolve()
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("Invalid local dashboard port")
    with _lock(root):
        old = _state(root)
        if old:
            if old["port"] != port:
                raise ValueError("Dashboard already running on another port")
            if _health(port, old["instance"]):
                return old
            raise RuntimeError("Existing dashboard is not responding; restart it")
        key_path = directory(root) / "access.key"
        if not key_path.exists():
            fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as stream:
                stream.write(secrets.token_urlsafe(32) + "\n")
        if key_path.is_symlink() or key_path.stat().st_mode & 0o077:
            raise ValueError("Unsafe local access key")
        key = key_path.read_text().strip()
        if not 20 <= len(key) <= 128:
            raise ValueError("Invalid local access key")
        instance = str(uuid4())
        venv = root / ".venv/bin/python"
        executable = str(venv) if venv.exists() else sys.executable
        environment = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
        log = directory(root) / "server.log"
        descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(descriptor, "a") as output:
            process = subprocess.Popen(
                [
                    executable,
                    "-m",
                    "job_watcher.dashboard.server",
                    "--root",
                    str(root),
                    "--port",
                    str(port),
                    "--key-file",
                    str(key_path),
                    "--instance",
                    instance,
                ],
                cwd=root,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                start_new_session=True,
            )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(
                    "Dashboard could not start; inspect private dashboard server log"
                )
            if _health(port, instance):
                data = dict(pid=process.pid, port=port, instance=instance)
                path = directory(root) / "process.json"
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w") as output:
                    json.dump(data, output)
                _children[process.pid] = process
                return data
            time.sleep(0.1)
        process.terminate()
        process.wait(timeout=5)
        raise RuntimeError("Dashboard startup timed out")


def stop_dashboard(root):
    with _lock(root):
        data = _state(root)
        if data:
            os.kill(data["pid"], signal.SIGTERM)
            child = _children.pop(data["pid"], None)
            if child:
                child.wait(timeout=5)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and _health(data["port"], data["instance"]):
                time.sleep(0.1)
        path = directory(root) / "process.json"
        if path.exists():
            path.unlink()


def open_dashboard(root, port=8787, *, browser=webbrowser.open, terminal=False):
    data = ensure_dashboard(root, port)
    key = (directory(root) / "access.key").read_text().strip()
    query = "?view=terminal" if terminal else ""
    return browser(f"http://127.0.0.1:{data['port']}/{query}#key={key}")


def wait_operation(provider, action):
    provider.control(action)
    printed = 0
    while True:
        with provider.lock:
            operation = dict(provider.operation)
        output = operation["output"]
        if len(output) > printed:
            print(output[printed:], end="", flush=True)
            printed = len(output)
        if operation["state"] != "running":
            if operation["state"] != "succeeded":
                raise RuntimeError("Operation failed; inspect service output")
            return
        time.sleep(0.1)


def main(argv=None, *, root=None):
    parser = argparse.ArgumentParser(description="JobMagnique local monitor and live terminal")
    parser.add_argument(
        "command",
        nargs="?",
        default="dashboard",
        choices=["start", "stop", "restart", "status", "logs", "dashboard", "terminal", "help"],
    )
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--json", action="store_true", help="show the full status snapshot as JSON")
    args = parser.parse_args(argv)
    if args.json and args.command != "status":
        parser.error("--json requires status")
    root = Path(root or Path(__file__).resolve().parents[3]).resolve()
    if args.command == "help":
        print(
            "JobMagnique: start | stop | restart | status [--json] | logs | dashboard | terminal | help\n"
            "The dashboard has live vacancies, real logs, and Start/Stop controls.\n"
            "stop preserves data. Telegram: /overview /monitor /cancel /status /pause /resume /help."
        )
        return 0
    try:
        provider = ComposeProvider(root)
        if args.command == "logs":
            return subprocess.call(
                provider.prefix + ["logs", "--follow", "--tail=100", *APPS],
                cwd=root,
                env=provider.env,
            )
        if args.command == "status":
            status = provider.status()
            print(
                json.dumps(status, indent=2)
                if args.json
                else format_status(status, expected=("postgres", "rabbitmq", *provider.apps))
            )
            return 0
        if args.command in {"start", "stop", "restart"}:
            wait_operation(provider, args.command)
            if args.command in {"stop", "restart"}:
                stop_dashboard(root)
            if args.command == "stop":
                print("Monitoring stopped. Data and sessions retained.")
                return 0
        from .worker_lifecycle import ensure_worker

        ensure_worker(root)
        ensure_worker(root, component="writer")
        ensure_worker(root, component="assistant")
        ensure_worker(root, component="jev")
        ensure_dashboard(root, args.port)
        print(f"Local monitor: http://127.0.0.1:{args.port}/")
        if not args.no_open:
            if not open_dashboard(root, args.port, terminal=args.command == "terminal"):
                print("Browser did not open. Use the local URL in your existing signed-in browser.")
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
