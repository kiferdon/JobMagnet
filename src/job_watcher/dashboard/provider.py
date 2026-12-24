"""Fixed local Compose operations; service-owned CLI reads, never foreign SQL."""

from datetime import UTC, datetime
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import subprocess
from threading import Lock, Thread, Timer
import time
from uuid import uuid4

APPS = ["telegram-reader", "web-reader", "matcher", "telegram-bot", "application-writer"]
RENDERING_SERVICES = ["render-gateway", "renderer"]


def rendering_enabled(root):
    """Whether the rendered web-reader config turns on sandboxed rendering."""
    path = Path(root) / "private/live/web-reader.json"
    if not path.is_file():
        return False
    content = json.loads(path.read_text()).get("content") or {}
    return bool(content.get("enabled") and (content.get("rendering") or {}).get("enabled"))


def live_compose_arguments(root):
    """Compose files (and profile) for the live project; rendering adds its overlays."""
    root = Path(root)
    arguments = ["-f", str(root / "compose.yaml"), "-f", str(root / "docker" / "compose.live.yaml")]
    if rendering_enabled(root):
        arguments += [
            "-f",
            str(root / "docker" / "compose.rendering.yaml"),
            "-f",
            str(root / "docker" / "compose.live.rendering.yaml"),
            "--profile",
            "rendering",
        ]
    return arguments


@contextmanager
def operation_lock(root):
    directory = root / "private/dashboard"
    if directory.is_symlink():
        raise ValueError("Unsafe dashboard directory")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    descriptor = os.open(
        directory / "operation.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


class ComposeProvider:
    def __init__(self, root, runner=subprocess.run, popen=subprocess.Popen):
        self.root = Path(root).resolve()
        self.apps = [name for name in APPS if name not in {"web-reader", "application-writer"}]
        web_config = self.root / "private/live/web-reader.json"
        if web_config.is_file() and json.loads(web_config.read_text()).get("hirify_enabled"):
            self.apps = [name for name in APPS if name != "application-writer"]
        writer_config = self.root / "private/live/application-writer.json"
        if writer_config.is_file() and json.loads(writer_config.read_text()).get("writer", {}).get(
            "enabled"
        ):
            self.apps.append("application-writer")
        if rendering_enabled(self.root):
            if "web-reader" not in self.apps:
                self.apps.insert(APPS.index("web-reader"), "web-reader")
            self.apps.extend(RENDERING_SERVICES)
        self.runner = runner
        self.popen = popen
        self.env = {
            **os.environ,
            "JOB_WATCHER_UID": str(os.getuid()),
            "JOB_WATCHER_GID": str(os.getgid()),
        }
        self.prefix = [
            "docker",
            "compose",
            "-p",
            "jobmagnique-live",
            *live_compose_arguments(self.root),
        ]
        self.lock = Lock()
        self.operation = None
        self.cache = None
        self.cache_until = 0
        self.redactions = []
        if (self.root / ".env").exists():
            for line in (self.root / ".env").read_text().splitlines():
                if "=" in line and "PASSWORD" in line.split("=", 1)[0]:
                    self.redactions.append(line.split("=", 1)[1].strip().strip("\"'"))
        for name in ["telegram-reader.json", "telegram-bot.json", "writer-service.json"]:
            path = self.root / "secrets" / name
            if path.is_file():
                self.redactions.extend(str(v) for v in json.loads(path.read_text()).values())
        key_path = self.root / "secrets/hirify-key.txt"
        if key_path.is_file():
            self.redactions.append(key_path.read_text().strip())

    def redact(self, text):
        for value in self.redactions:
            if value:
                text = text.replace(value, "<redacted>")
        return text

    def run(self, args, timeout=25):
        result = self.runner(
            self.prefix + args,
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        if result.returncode:
            raise RuntimeError("Service command unavailable")
        return result.stdout

    def cli(self, service, command, *args):
        if self.runner is subprocess.run:
            from job_watcher.exec_session import compose_command

            try:
                return compose_command(
                    self.prefix, self.root, service, command, args=args, timeout=25
                )
            except RuntimeError:
                raise RuntimeError("Service command unavailable") from None
        return json.loads(
            self.run(
                ["exec", "-T", service, "python", "-m", "job_watcher", service, command, *args]
            )
        )

    def feed(self, filters):
        from job_watcher.matcher.feed import _parameters

        _parameters(**filters)
        args = [
            "--" + key.replace("_", "-") + "=" + str(value)
            for key, value in filters.items()
            if value is not None
        ]
        return self.cli("matcher", "feed", *args)

    def item(self, ident, publication=0):
        return self.cli("matcher", "feed-item", ident, "--publication=" + str(publication))

    def source_stats(self, *, days=30, minimum_sample=20):
        from job_watcher.matcher.source_statistics import statistics_parameters

        statistics_parameters(days=days, minimum_sample=minimum_sample)
        return self.cli(
            "matcher",
            "source-stats",
            "--days=" + str(days),
            "--minimum-sample=" + str(minimum_sample),
        )

    def status(self):
        with self.lock:
            if self.cache is not None and time.monotonic() < self.cache_until:
                return {**self.cache, "operation": dict(self.operation) if self.operation else None}
        return self._read_status()

    def _read_status(self):
        raw = self.run(["ps", "--all", "--format", "json"])
        rows = (
            json.loads(raw)
            if raw.strip().startswith("[")
            else [json.loads(line) for line in raw.splitlines() if line.strip()]
        )
        services = []
        for row in rows:
            name = row.get("Service")
            if name not in APPS + RENDERING_SERVICES + ["postgres", "rabbitmq"]:
                continue
            item = dict(
                service=name,
                state=row.get("State"),
                health=row.get("Health"),
                exit_code=row.get("ExitCode"),
            )
            if name in APPS and row.get("State") == "running":
                try:
                    detail = self.cli(name, "status")
                    item.update(
                        {
                            k: v
                            for k, v in detail.items()
                            if k not in {"recent_publications", "confirmed_alerts"}
                        }
                    )
                    if "sources" in item:
                        item["sources"] = [
                            {
                                k: v
                                for k, v in s.items()
                                if k not in {"peer_id", "baseline_id", "history_cursor"}
                            }
                            for s in item["sources"]
                        ]
                except Exception:
                    item["status_error"] = "Service status unavailable"
            services.append(item)
        from .worker_lifecycle import worker_status

        for component in ("matcher", "jev", "writer", "assistant"):
            worker = worker_status(self.root, component=component)
            if worker["state"] != "disabled":
                services.append(worker)
        data = dict(services=services, checked_at=datetime.now(UTC).isoformat())
        with self.lock:
            self.cache = data
            self.cache_until = time.monotonic() + 5
            return {**data, "operation": dict(self.operation) if self.operation else None}

    def logs(self, services, tail):
        if not set(services) <= set(APPS + ["postgres", "rabbitmq"]) or not 1 <= tail <= 500:
            raise ValueError("Invalid log selection")
        # Compose logs may place application stderr on its own stderr stream.
        result = self.runner(
            self.prefix + ["logs", "--no-color", "--timestamps", "--tail=" + str(tail), *services],
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=15,
        )
        if result.returncode:
            raise RuntimeError("Logs unavailable")
        return dict(
            text=self.redact(result.stdout + result.stderr)[-100000:],
            services=services,
            checked_at=datetime.now(UTC).isoformat(),
        )

    def control(self, action):
        commands = {
            "start": ["up", "-d", "--wait", *self.apps],
            "stop": ["stop"],
            "restart": ["restart", *self.apps],
        }
        if action not in commands:
            raise ValueError("Invalid operation")
        with self.lock:
            if self.operation and self.operation["state"] == "running":
                return dict(self.operation)
            operation = dict(
                id=str(uuid4()),
                action=action,
                state="running",
                output="",
                started_at=datetime.now(UTC).isoformat(),
            )
            self.operation = operation

        def perform():
            try:
                with operation_lock(self.root):
                    from .worker_lifecycle import ensure_worker, stop_worker

                    if action in {"stop", "restart"}:
                        stop_worker(self.root)
                        stop_worker(self.root, component="writer")
                        stop_worker(self.root, component="assistant")
                        stop_worker(self.root, component="jev")
                    process = self.popen(
                        self.prefix + commands[action],
                        cwd=self.root,
                        env=self.env,
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                    )
                    timer = Timer(180, process.terminate)
                    timer.daemon = True
                    timer.start()
                    try:
                        for line in process.stdout:
                            with self.lock:
                                operation["output"] = (operation["output"] + self.redact(line))[
                                    -60000:
                                ]
                        code = process.wait(timeout=10)
                    finally:
                        timer.cancel()
                        process.stdout.close()
                with self.lock:
                    operation["state"] = "succeeded" if code == 0 else "failed"
                    operation["exit_code"] = code
                    self.cache_until = 0
                    if code == 0 and action in {"start", "restart"}:
                        ensure_worker(self.root)
                        ensure_worker(self.root, component="writer")
                        ensure_worker(self.root, component="assistant")
                        ensure_worker(self.root, component="jev")
            except Exception:
                with self.lock:
                    operation["state"] = "failed"
                    self.cache_until = 0

        Thread(target=perform, daemon=True).start()
        return dict(operation)
