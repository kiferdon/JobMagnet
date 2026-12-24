"""Host conversational actor; bot-owned CLI checkpoints every durable transition."""

import argparse
from pathlib import Path
import signal
from threading import Event
import json

from job_watcher.application_writer.codex import WriterModelError
from job_watcher.assistant.actions import execute_assistant_plan
from job_watcher.assistant.codex import AssistantCodexClient
from job_watcher.assistant.context import ProjectBridge, build_assistant_context
from job_watcher.assistant.read_loop import interpret_with_reads
from job_watcher.telegram_bot.assistant_repository import AssistantTaskClaim


from .inference_admission import admitted_worker, ensure_turn, release_turn


@admitted_worker("assistant")
def run_assistant_once(root, *, bridge=None, client_factory=AssistantCodexClient):
    bridge = bridge or ProjectBridge(root)
    raw = bridge.command("assistant-claim")
    if not raw:
        return False
    claim = AssistantTaskClaim.model_validate_json(json.dumps(raw))
    # Saved read rounds travel separately; service commands need only the claim identity.
    observations = claim.observations
    claim = claim.model_copy(update={"observations": []})
    # Saved outcomes can hold read rows; commands re-read durable state themselves.
    wire = claim.model_dump(mode="json", exclude={"outcomes"})
    usage = {}
    try:
        context = build_assistant_context(root, claim, bridge)
        if claim.context is None:
            bridge.command("assistant-context", {"claim": wire, "context": context})
            claim = claim.model_copy(update={"context": context})
        plan = claim.plan
        if plan is None:
            client = client_factory(claim.settings)
            plan, observations, usage = interpret_with_reads(
                claim.model_copy(update={"observations": observations}),
                context,
                bridge,
                # The turn taken before the claim covers every round; releasing it between
                # rounds could leave the leased task waiting behind other model work.
                lambda value: (ensure_turn(), client.interpret(claim, value))[1],
                lambda observation: bridge.command(
                    "assistant-observation", {"claim": wire, "observation": observation}
                ),
            )
            bridge.command(
                "assistant-plan",
                {"claim": wire, "plan": plan.model_dump(mode="json"), "usage": usage},
            )
        release_turn()
        result = execute_assistant_plan(
            root,
            claim,
            plan,
            bridge,
            context=context,
            observations=observations,
            checkpoint=lambda key, outcome: bridge.command(
                "assistant-action", {"claim": wire, "key": key, "outcome": outcome}
            ),
        )
        # The service rebuilds the result from saved outcomes; read rows stay out of the payload.
        result["actions"] = {
            key: {k: v for k, v in outcome.items() if k != "read"}
            for key, outcome in result["actions"].items()
        }
        bridge.command("assistant-complete", {"claim": wire, "result": result, "usage": usage})
    except WriterModelError as error:
        bridge.command("assistant-defer", {"claim": wire, "error_code": error.code})
    except (ValueError, OSError, RuntimeError):
        bridge.command("assistant-defer", {"claim": wire, "error_code": "assistant_invalid_result"})
    return True


def run_deployment_once(root, *, bridge=None):
    from job_watcher.assistant.deployment import (
        deploy_project_change,
        pending_host_operations,
        mark_reported,
    )

    bridge = bridge or ProjectBridge(root)
    pending = pending_host_operations(root)
    saved = pending[0] if pending else None
    operation = saved["operation"] if saved else bridge.command("assistant-deploy-claim")
    if not operation:
        return False
    result = saved.get("result") if saved else None
    result = result or deploy_project_change(root, operation, bridge=bridge)
    bridge.command("assistant-deploy-result", {"operation": operation, "result": result})
    mark_reported(root, operation)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--instance", required=True)
    args = parser.parse_args(argv)
    import fcntl
    import os
    from job_watcher.assistant.proposals import safe_path

    directory = safe_path(args.root.resolve(), "private/assistant-worker")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(directory / "run.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return 0
    stop = Event()
    for sig in [signal.SIGTERM, signal.SIGINT]:
        signal.signal(sig, lambda *_: stop.set())
    while not stop.is_set():
        try:
            if not run_deployment_once(args.root) and not run_assistant_once(args.root):
                stop.wait(3)
        except Exception:
            print(
                json.dumps(
                    {"component": "project_assistant", "error_code": "assistant_worker_unavailable"}
                ),
                flush=True,
            )
            stop.wait(10)


if __name__ == "__main__":
    main()
