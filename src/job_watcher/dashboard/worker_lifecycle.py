"""Identity-checked host worker lifecycle; dashboard shutdown is independent."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from uuid import uuid4

MODULE = "job_watcher.dashboard.codex_worker"
_children = {}


def _spec(component):
    return {
        "matcher": ("codex-worker", MODULE, "matcher", "codex", "codex-matcher"),
        "assistant": (
            "assistant-worker",
            "job_watcher.dashboard.assistant_worker",
            "telegram-bot",
            "assistant",
            "project-assistant",
        ),
        "jev": (
            "jev-worker",
            "job_watcher.dashboard.jev_worker",
            "matcher",
            "jev",
            "jev-shadow",
        ),
        "writer": (
            "writer-worker",
            "job_watcher.dashboard.writer_worker",
            "application-writer",
            "writer",
            "resume-writer",
        ),
    }[component]


def _directory(root, component="matcher"):
    path = Path(root).resolve() / "private" / _spec(component)[0]
    if path.is_symlink():
        raise ValueError("Unsafe worker directory")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


@contextmanager
def _lock(root, component="matcher"):
    descriptor = os.open(
        _directory(root, component) / "lifecycle.lock",
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
        0o600,
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _state(root, component="matcher"):
    path = _directory(root, component) / "process.json"
    try:
        if path.is_symlink() or path.stat().st_mode & 0o077:
            return None
        state = json.loads(path.read_text())
        if type(state["pid"]) is not int or state["pid"] <= 1:
            return None
        values = (Path("/proc") / str(state["pid"]) / "cmdline").read_bytes().split(b"\0")
        if not all(
            v.encode() in values
            for v in [_spec(component)[1], str(Path(root).resolve()), state["instance"]]
        ):
            return None
        return state
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _enabled(root, component="matcher"):
    path = Path(root) / "private/live" / (_spec(component)[2] + ".json")
    return path.is_file() and json.loads(path.read_text()).get(_spec(component)[3], {}).get(
        "enabled", False
    )


def ensure_worker(root, component="matcher"):
    root = Path(root).resolve()
    if not _enabled(root, component):
        return None
    with _lock(root, component):
        old = _state(root, component)
        if old:
            return old
        instance = str(uuid4())
        executable = root / ".venv/bin/python"
        descriptor = os.open(
            _directory(root, component) / "worker.log",
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(descriptor, "a") as output:
            process = subprocess.Popen(
                [
                    str(executable) if executable.exists() else sys.executable,
                    "-m",
                    _spec(component)[1],
                    "--root",
                    str(root),
                    "--instance",
                    instance,
                ],
                cwd=root,
                env={**os.environ, "PYTHONPATH": str(root / "src")},
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                start_new_session=True,
            )
        state = dict(pid=process.pid, instance=instance)
        _children[process.pid] = process
        descriptor = os.open(
            _directory(root, component) / "process.json",
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(descriptor, "w") as stream:
            json.dump(state, stream)
        return state


def stop_worker(root, component="matcher"):
    with _lock(root, component):
        state = _state(root, component)
        if state:
            try:
                os.killpg(state["pid"], signal.SIGTERM)
            except ProcessLookupError:
                pass
            child = _children.pop(state["pid"], None)
            if child:
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(state["pid"], signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait(timeout=5)
            else:
                deadline = time.monotonic() + 2
                while _state(root, component) and time.monotonic() < deadline:
                    time.sleep(0.1)
                if _state(root, component):
                    try:
                        os.killpg(state["pid"], signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        (_directory(root, component) / "process.json").unlink(missing_ok=True)


def worker_status(root, component="matcher"):
    enabled = _enabled(root, component)
    return dict(
        service=_spec(component)[4],
        state=("running" if _state(root, component) else "stopped") if enabled else "disabled",
    )
