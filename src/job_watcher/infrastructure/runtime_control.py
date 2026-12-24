"""Service-owned deployment drains and nonsecret loaded-runtime evidence."""

from pathlib import Path
from datetime import UTC, datetime
import json
import os


def config_fingerprint(config):
    from job_watcher.assistant.proposals import encoded, digest

    return digest(encoded(config.model_dump(mode="json")))


def record_loaded(settings, targets=None):
    path = Path("/tmp/job-watcher-runtime.json")
    if path.is_symlink():
        raise ValueError("Unsafe runtime evidence file")
    data = {
        "service": settings.service,
        "loaded_config_sha256": config_fingerprint(settings.config),
        "pid": os.getpid(),
        "started_at": datetime.now(UTC).isoformat(),
        "required_components": sorted(
            {
                {
                    "_relay": "relay",
                    "_consume": "consumer",
                    "_work": "worker",
                    "_live_poller": "bot_poller",
                    "_live_sender": "bot_sender",
                    "_live_reader": "source_scan",
                }[t.__name__]
                for t in targets or []
                if t.__name__
                in {"_relay", "_consume", "_work", "_live_poller", "_live_sender", "_live_reader"}
            }
        ),
    }
    options = getattr(
        settings.config,
        {"matcher": "codex", "application_writer": "writer", "telegram_bot": "assistant"}.get(
            settings.service, "_none"
        ),
        None,
    )
    if options is not None:
        data["loaded_models"] = {
            key: getattr(options, key)
            for key in ["model", "reasoning", "validation_model", "validation_reasoning"]
            if hasattr(options, key)
        }
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(data, stream)


def loaded_evidence(service):
    path = Path("/tmp/job-watcher-runtime.json")
    try:
        if path.is_symlink() or path.stat().st_mode & 0o077:
            return {}
        data = json.loads(path.read_text())
        if data["service"] != service:
            return {}
        from .runtime_health import runtime_health

        data["runtime_health"] = runtime_health(data)
        return data
    except (OSError, ValueError, KeyError):
        return {}


def draining(conn):
    # Serialize claim admission against a concurrent drain request.
    row = conn.execute(
        "SELECT drain_operation FROM runtime_control WHERE singleton FOR SHARE"
    ).fetchone()
    return bool(row and row[0])


def set_drain(conn, arguments, now):
    from uuid import UUID

    operation = UUID(arguments["operation_id"])
    current = conn.execute(
        "SELECT drain_operation FROM runtime_control WHERE singleton FOR UPDATE"
    ).fetchone()[0]
    if current is not None and current != operation:
        raise ValueError("A different deployment already owns the service drain")
    conn.execute(
        "UPDATE runtime_control SET drain_operation=%s,updated_at=%s WHERE singleton",
        (operation if arguments["enabled"] else None, now),
    )
    return {"accepted": True}


def drain_status(conn, service, *, now=None):
    count = conn.execute("SELECT count(*) FROM jobs WHERE state='processing'").fetchone()[0]
    if service == "application_writer":
        count += conn.execute(
            "SELECT count(*) FROM draft_jobs WHERE state='processing'"
        ).fetchone()[0]
    elif service == "matcher":
        now = now or datetime.now(UTC)
        count += conn.execute(
            "SELECT count(*) FROM codex_jobs WHERE state='processing'"
        ).fetchone()[0]
        count += conn.execute(
            "SELECT count(*) FROM feedback_inputs WHERE state='processing' AND lease_until>%s",
            (now,),
        ).fetchone()[0]
        count += conn.execute(
            "SELECT count(*) FROM post_triage_jobs WHERE state='processing' AND lease_until>%s",
            (now,),
        ).fetchone()[0]
    elif service == "telegram_bot":
        count += conn.execute(
            "SELECT count(*) FROM outbound_parts WHERE state='sending'"
        ).fetchone()[0]
        count += conn.execute(
            "SELECT count(*) FROM assistant_tasks WHERE state IN ('interpreting','preparing')"
        ).fetchone()[0]
    return {"active": count}
