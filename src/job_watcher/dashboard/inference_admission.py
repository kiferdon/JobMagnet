"""Fair, content-free host model admission with inherited kernel process fencing."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import time
from uuid import uuid4

_CURRENT = ContextVar("model_admission", default=None)
_SESSION = ContextVar("worker_admission", default=None)


def process_identity(pid):
    try:
        data = (Path("/proc") / str(pid) / "stat").read_text()
        fields = data[data.rindex(")") + 2 :].split()
        if fields[0] in {"Z", "X"}:
            return None
        return {
            "pid": pid,
            "start": fields[19],
            "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        }
    except (OSError, ValueError, IndexError):
        return None


def alive(identity):
    return bool(identity and process_identity(identity["pid"]) == identity)


def client_group_alive(ticket):
    if alive(ticket.get("client")):
        return True
    pgid = ticket.get("client_pgid")
    minimum = ticket.get("client_group_start")
    if not pgid or minimum is None:
        return False
    try:
        if (
            ticket.get("client_group_boot")
            != Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        ):
            return False
        for path in Path("/proc").iterdir():
            if not path.name.isdigit():
                continue
            try:
                data = (path / "stat").read_text()
                fields = data[data.rindex(")") + 2 :].split()
                if (
                    fields[0] not in {"Z", "X"}
                    and int(fields[2]) == pgid
                    and int(fields[3]) == pgid
                    and int(fields[19]) >= minimum
                ):
                    return True
            except (OSError, ValueError, IndexError):
                continue
    except OSError:
        # Missing process evidence is not permission to overlap an uncertain client.
        return True
    return False


def choose_ticket(queue, burst, now):
    if not queue:
        return None
    aged = [v for v in queue if v["component"] == "writer" and now - v["created"] >= 180]
    matching = [v for v in queue if v["component"] == "matcher"]
    interactive = [v for v in queue if v["component"] == "assistant"]
    selected = aged or (matching if burst >= 3 and matching else interactive) or matching or queue
    return min(selected, key=lambda v: (v["created"], v["id"]))


def _directory(root):
    from job_watcher.assistant.proposals import safe_path

    directory = safe_path(Path(root).resolve(), "private/model-admission")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    return directory


@contextmanager
def _state(directory):
    descriptor = os.open(directory / "queue.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        path = directory / "state.json"
        if path.is_symlink():
            raise ValueError("Unsafe admission state")
        value = json.loads(path.read_text()) if path.exists() else {"queue": [], "burst": 0}
        value["queue"] = [v for v in value["queue"] if alive(v["worker"])]
        yield value
        from job_watcher.assistant.deployment import atomic_write

        atomic_write(path, json.dumps(value))
    finally:
        os.close(descriptor)


@contextmanager
def model_turn(root, component, task_id, *, heartbeat=None):
    if component not in {"assistant", "matcher", "writer"}:
        raise ValueError("Unknown model component")
    current = _CURRENT.get()
    if current is not None:
        yield current
        return
    directory = _directory(root)
    ticket = {
        "id": str(uuid4()),
        "task": str(task_id),
        "component": component,
        "created": time.time(),
        "worker": process_identity(os.getpid()),
    }
    with _state(directory) as state:
        state["queue"].append(ticket)
    descriptor = os.open(directory / "active.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    acquired = False
    token = None
    last_heartbeat = 0
    try:
        while not acquired:
            with _state(directory) as state:
                chosen = choose_ticket(state["queue"], state["burst"], time.time())
                # Even a dead parent cannot release the kernel lock held by its live client.
                old = state.get("active")
                orphan_alive = old and client_group_alive(old)
                if chosen and chosen["id"] == ticket["id"] and not orphan_alive:
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                        state["queue"] = [v for v in state["queue"] if v["id"] != ticket["id"]]
                        state["burst"] = state["burst"] + 1 if component == "assistant" else 0
                        state["active"] = ticket
                    except BlockingIOError:
                        pass
            if not acquired:
                if heartbeat and time.monotonic() - last_heartbeat >= 20:
                    heartbeat()
                    last_heartbeat = time.monotonic()
                time.sleep(0.15)
        token = _CURRENT.set({"directory": directory, "descriptor": descriptor, "id": ticket["id"]})
        yield _CURRENT.get()
    finally:
        if token is not None:
            _CURRENT.reset(token)
        with _state(directory) as state:
            state["queue"] = [v for v in state["queue"] if v["id"] != ticket["id"]]
            active = state.get("active")
            if active and active["id"] == ticket["id"] and not client_group_alive(active):
                state.pop("active", None)
        os.close(descriptor)


def tracked_run(args, **kwargs):
    current = _CURRENT.get()
    if current is None:
        return subprocess.run(args, **kwargs)
    timeout = kwargs.pop("timeout", None)
    input_value = kwargs.pop("input", None)
    capture = kwargs.pop("capture_output", False)
    if capture:
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if input_value is not None:
        kwargs["stdin"] = subprocess.PIPE
    group_start = int(float(Path("/proc/uptime").read_text().split()[0]) * os.sysconf("SC_CLK_TCK"))
    group_boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    process = subprocess.Popen(
        args, pass_fds=(current["descriptor"],), start_new_session=True, **kwargs
    )
    with _state(current["directory"]) as state:
        if state.get("active", {}).get("id") == current["id"]:
            state["active"]["client"] = process_identity(process.pid)
            state["active"]["client_pgid"] = process.pid
            state["active"]["client_group_start"] = group_start
            state["active"]["client_group_boot"] = group_boot
    try:
        stdout, stderr = process.communicate(input_value, timeout=timeout)
    except BaseException:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        raise
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def release_turn():
    session = _SESSION.get()
    if session and session["manager"] is not None:
        session["manager"].__exit__(None, None, None)
        session["manager"] = None


def ensure_turn():
    session = _SESSION.get()
    if session and session["manager"] is None:
        manager = model_turn(
            session["root"],
            session["component"],
            session["task"],
            heartbeat=session.get("heartbeat"),
        )
        manager.__enter__()
        session["manager"] = manager


def set_stage_heartbeat(task_id, heartbeat):
    session = _SESSION.get()
    if session:
        session["task"] = str(task_id)
        session["heartbeat"] = heartbeat


def call_model(fn):
    ensure_turn()
    try:
        return fn()
    finally:
        release_turn()


def admitted_worker(component):
    def decorate(fn):
        @wraps(fn)
        def run(root, *args, **kwargs):
            session = {"root": root, "component": component, "task": "claim", "manager": None}
            token = _SESSION.set(session)
            try:
                ensure_turn()  # Waiting does not claim a service lease or consume an attempt.
                return fn(root, *args, **kwargs)
            finally:
                release_turn()
                _SESSION.reset(token)

        return run

    return decorate
