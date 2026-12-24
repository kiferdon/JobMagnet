"""Host inference helper; all persistence goes through the owning matcher CLI."""

import argparse
from datetime import UTC, datetime
import fcntl
import json
import os
from pathlib import Path
import signal
from threading import Event

from job_watcher.contracts.live import LiveProfile
from job_watcher.contracts.semantic import CodexSettings
from job_watcher.exec_session import compose_command
from job_watcher.matcher.codex import CodexClient, CodexError

from .inference_admission import admitted_worker, call_model


# codex-claim reconciles a page of vacancies and may wait for the batch lock. A client
# timeout does not stop the command in the container: it still leases a batch whose
# result is then lost until the lease expires, so the claim gets room to finish.
_COMMAND_TIMEOUTS = {"codex-claim": 300}


def service_command(root, command, payload=None):
    prefix = [
        "docker",
        "compose",
        "-p",
        "jobmagnique-live",
        "-f",
        str(root / "compose.yaml"),
        "-f",
        str(root / "docker" / "compose.live.yaml"),
    ]
    try:
        return compose_command(
            prefix,
            root,
            "matcher",
            command,
            payload,
            timeout=_COMMAND_TIMEOUTS.get(command, 30),
        )
    except RuntimeError:
        raise RuntimeError("matcher_command_unavailable") from None


@admitted_worker("matcher")
def run_once(root, *, command=service_command, client_factory=None):
    batch = command(root, "codex-claim")
    if not batch:
        return False
    config = CodexSettings.model_validate_json(json.dumps(batch["options"]))
    profiles = [LiveProfile.model_validate_json(json.dumps(p)) for p in batch.get("profiles", [])]
    response, usage, error = None, {}, None
    try:
        client = (client_factory or CodexClient)(config)
        if batch.get("kind") == "feedback":
            response, usage = call_model(lambda: client.interpret_feedback(batch["feedback"]))
        elif batch.get("kind") == "post_triage":
            response, usage = call_model(lambda: client.segment_post(batch["triage"]))
        else:
            response, usage = call_model(lambda: client.evaluate(batch["items"], profiles))
    except CodexError as failure:
        error = failure.code
    result = command(
        root,
        "codex-complete",
        dict(token=batch["token"], response=response, usage=usage, error=error),
    )
    print(
        json.dumps(
            dict(
                component="codex_matcher",
                at=datetime.now(UTC).isoformat(),
                items=len(batch.get("items", [None])),
                kind=batch.get("kind", "matching"),
                completed=result["completed"],
                error_code=error,
                **usage,
            )
        ),
        flush=True,
    )
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--instance", required=True)
    args = parser.parse_args()
    directory = args.root / "private/codex-worker"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(directory / "run.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 1
        while not stop.is_set():
            try:
                worked = run_once(args.root)
                if not worked:
                    stop.wait(15)
            except Exception:
                print(
                    json.dumps(
                        dict(
                            component="codex_matcher",
                            error_code="matcher_worker_unavailable",
                            at=datetime.now(UTC).isoformat(),
                        )
                    ),
                    flush=True,
                )
                stop.wait(30)
    finally:
        os.close(descriptor)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
