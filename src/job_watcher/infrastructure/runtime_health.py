"""Volatile, secret-free evidence from actual runtime component loops."""

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import tempfile


def write_activity(service, component, state):
    if not all(re.fullmatch(r"[a-z_]{1,80}", name) for name in [service, component]):
        return
    path = Path("/tmp") / f"job-watcher-health-{service}-{component}.json"
    if path.is_symlink():
        return
    data = {"state": state, "at": datetime.now(UTC).isoformat(), "pid": os.getpid()}
    temporary = None
    try:
        descriptor, temporary = tempfile.mkstemp(prefix=".health-", dir=path.parent)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(data, stream)
        os.replace(temporary, path)
    except OSError:
        pass
    finally:
        if temporary:
            Path(temporary).unlink(missing_ok=True)


def runtime_health(evidence):
    now = datetime.now(UTC)
    components = {}
    try:
        started = datetime.fromisoformat(evidence["started_at"])
        for component in evidence["required_components"]:
            path = Path("/tmp") / f"job-watcher-health-{evidence['service']}-{component}.json"
            if path.is_symlink() or path.stat().st_mode & 0o077:
                raise ValueError("unsafe health evidence")
            value = json.loads(path.read_text())
            at = datetime.fromisoformat(value["at"])
            # Evidence from an older parent or a stale loop is insufficient.
            components[component] = (
                value["state"] in {"ready", "waiting"}
                and at >= started
                and 0 <= (now - at).total_seconds() <= 120
                and Path("/proc", str(value["pid"])).exists()
            )
        parent_live = Path("/proc", str(evidence["pid"])).exists()
        return {
            "healthy": parent_live and bool(components) and all(components.values()),
            "components": components,
        }
    except (OSError, ValueError, KeyError, TypeError):
        return {"healthy": False, "components": components}
