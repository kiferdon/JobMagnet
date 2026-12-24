"""Warm service CLI sessions over one long-lived `docker compose exec` pipe.

Host workers poll service-owned CLI commands every few seconds. Starting a fresh
`docker compose exec ... python -m job_watcher` per poll costs a Compose client and a
cold interpreter that imports the whole package, about a second of a full core each
time. A session keeps one interpreter per service running inside the container and
feeds it the same commands, so an idle poll costs one database round trip.

The container side runs ``python -m job_watcher <service> exec-session``: it reads one
JSON request per line ({"id", "args", "stdin"}), runs the ordinary CLI ``main`` with
that stdin and a captured stdout, and answers one JSON line ({"id", "code",
"stdout"}). Commands keep their own transactions, validation and exit codes, so a
session changes how a command is started, never what it does. The session ends when
its stdin closes: the host closes it, or the Compose client dies and Docker closes it.

A request is never retried: once it is written, the host cannot know whether the
command ran, so a broken session fails that call exactly as a failed one-shot exec
did. Only a session already found dead before sending is replaced silently.
"""

import atexit
import io
import json
import os
import select
import subprocess
import sys
import time
from threading import Lock, Thread

# Long-running or interactive commands keep their dedicated process.
DENIED_COMMANDS = frozenset({"run", "authorize", "render-gateway", "exec-session"})
SERVICES = frozenset(
    {"telegram-reader", "web-reader", "matcher", "telegram-bot", "application-writer"}
)


def serve(service, *, requests=None, responses=None, dispatch=None):
    """Answer CLI requests for one service until the request stream ends."""
    if dispatch is None:
        from .cli import main as dispatch
    if requests is None:
        # The protocol owns private copies of fds 0/1. Stray writes to fd 1 (a library
        # printing, a C extension) go to stderr instead of corrupting a response line.
        requests = os.fdopen(os.dup(0), "r", encoding="utf-8")
        responses = os.fdopen(os.dup(1), "w", encoding="utf-8")
        devnull = os.open(os.devnull, os.O_RDONLY)
        os.dup2(devnull, 0)
        os.close(devnull)
        os.dup2(2, 1)
    for line in requests:
        identity, code, output = None, 2, ""
        try:
            request = json.loads(line)
            identity = request["id"]
            args = request["args"]
            stdin = request.get("stdin")
            if (
                not isinstance(identity, int)
                or not isinstance(args, list)
                or not args
                or not all(isinstance(value, str) for value in args)
                or args[0] in DENIED_COMMANDS
                or not (stdin is None or isinstance(stdin, str))
            ):
                raise ValueError("invalid session request")
        except (ValueError, KeyError, TypeError):
            pass
        else:
            code, output = _dispatch(dispatch, [service, *args], stdin)
        responses.write(json.dumps({"id": identity, "code": code, "stdout": output}) + "\n")
        responses.flush()
    return 0


def _dispatch(dispatch, argv, stdin):
    captured = io.StringIO()
    saved = sys.stdin, sys.stdout
    sys.stdin, sys.stdout = io.StringIO(stdin or ""), captured
    try:
        code = dispatch(argv)
    except SystemExit as stop:
        code = stop.code if isinstance(stop.code, int) else 1
    except Exception:
        code = 1
    finally:
        sys.stdin, sys.stdout = saved
    return code or 0, captured.getvalue()


class SessionClosed(RuntimeError):
    pass


class _Session:
    def __init__(self, argv, *, cwd, env, popen):
        self.process = popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.started = time.monotonic()
        self.used = self.started
        self.requests = 0
        self.buffer = b""

    def alive(self):
        return self.process.poll() is None

    def request(self, args, stdin, timeout):
        self.requests += 1
        identity = self.requests
        line = json.dumps({"id": identity, "args": list(args), "stdin": stdin}) + "\n"
        try:
            self.process.stdin.write(line.encode())
            self.process.stdin.flush()
        except (BrokenPipeError, ValueError):
            raise SessionClosed("service_session_closed") from None
        response = json.loads(self._read_line(timeout))
        if response.get("id") != identity:
            raise SessionClosed("service_session_desynchronized")
        self.used = time.monotonic()
        return response["code"], response["stdout"]

    def _read_line(self, timeout):
        deadline = time.monotonic() + timeout
        descriptor = self.process.stdout.fileno()
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(self.process.args, timeout)
            ready, _, _ = select.select([descriptor], [], [], remaining)
            if not ready:
                continue
            chunk = os.read(descriptor, 1 << 20)
            if not chunk:
                raise SessionClosed("service_session_closed")
            self.buffer += chunk
        line, self.buffer = self.buffer.split(b"\n", 1)
        return line.decode()

    def close(self, *, kill=False):
        try:
            if kill:
                self.process.kill()
            else:
                self.process.stdin.close()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        except OSError:
            pass
        finally:
            for stream in (self.process.stdin, self.process.stdout):
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass


class SessionPool:
    """Idle warm sessions per service; a busy session never serves a second caller."""

    def __init__(
        self,
        command_for,
        *,
        cwd=None,
        env=None,
        popen=subprocess.Popen,
        max_requests=500,
        max_age=900,
        idle_timeout=120,
        reap_interval=30,
    ):
        self.command_for = command_for
        self.cwd = cwd
        self.env = env
        self.popen = popen
        self.max_requests = max_requests
        self.max_age = max_age
        self.idle_timeout = idle_timeout
        self.reap_interval = reap_interval
        self.lock = Lock()
        self.idle = {}
        self.reaper = None
        self.closed = False

    def call(self, service, args, stdin=None, *, timeout=30):
        """Run one CLI command; returns (exit code, stdout)."""
        session = self._acquire(service)
        try:
            result = session.request(args, stdin, timeout)
        except BaseException:
            session.close(kill=True)
            raise
        self._release(service, session)
        return result

    def _expired(self, session, now):
        return (
            not session.alive()
            or session.requests >= self.max_requests
            or now - session.started >= self.max_age
            or now - session.used >= self.idle_timeout
        )

    def _acquire(self, service):
        stale = []
        with self.lock:
            if self.closed:
                raise SessionClosed("service_session_pool_closed")
            sessions = self.idle.setdefault(service, [])
            now = time.monotonic()
            session = None
            while sessions and session is None:
                candidate = sessions.pop()
                if self._expired(candidate, now):
                    stale.append(candidate)
                else:
                    session = candidate
            if self.reaper is None and self.reap_interval:
                self.reaper = Thread(target=self._reap_forever, daemon=True)
                self.reaper.start()
        for candidate in stale:
            candidate.close()
        if session is None:
            session = _Session(
                self.command_for(service), cwd=self.cwd, env=self.env, popen=self.popen
            )
        return session

    def _release(self, service, session):
        with self.lock:
            if not self.closed and not self._expired(session, time.monotonic()):
                self.idle.setdefault(service, []).append(session)
                return
        session.close()

    def reap(self):
        """Close idle sessions that are dead, too old or unused for too long."""
        stale = []
        with self.lock:
            now = time.monotonic()
            for service, sessions in self.idle.items():
                keep = [s for s in sessions if not self._expired(s, now)]
                stale += [s for s in sessions if s not in keep]
                self.idle[service] = keep
        for session in stale:
            session.close()

    def _reap_forever(self):
        while not self.closed:
            time.sleep(self.reap_interval)
            self.reap()

    def close(self):
        with self.lock:
            self.closed = True
            sessions = [s for group in self.idle.values() for s in group]
            self.idle = {}
        for session in sessions:
            session.close()


_POOLS = {}
_POOLS_LOCK = Lock()


def compose_pool(prefix, root):
    """The process-wide pool for one Compose installation (prefix + project directory)."""
    key = (tuple(str(part) for part in prefix), str(root))
    with _POOLS_LOCK:
        pool = _POOLS.get(key)
        if pool is None:
            prefix = list(key[0])

            def command_for(service):
                if service not in SERVICES:
                    raise ValueError("unsupported project service")
                return prefix + [
                    "exec",
                    "-T",
                    service,
                    "python",
                    "-m",
                    "job_watcher",
                    service,
                    "exec-session",
                ]

            pool = _POOLS[key] = SessionPool(
                command_for,
                cwd=root,
                env={
                    **os.environ,
                    "JOB_WATCHER_UID": str(os.getuid()),
                    "JOB_WATCHER_GID": str(os.getgid()),
                },
            )
        return pool


def compose_command(prefix, root, service, command, payload=None, *, args=(), timeout=30):
    """Run a service CLI command in a warm session and decode its JSON output.

    Raises RuntimeError on a nonzero exit or a broken session, and
    subprocess.TimeoutExpired on timeout, like the one-shot exec it replaces.
    """
    code, output = compose_pool(prefix, root).call(
        service,
        [command, *args],
        json.dumps(payload) if payload is not None else None,
        timeout=timeout,
    )
    if code:
        raise RuntimeError("service_command_failed")
    return json.loads(output)


@atexit.register
def _close_pools():
    with _POOLS_LOCK:
        pools = list(_POOLS.values())
        _POOLS.clear()
    for pool in pools:
        pool.close()
