"""Owning CLI dispatch for host assistant actors; never expose raw SQL."""

import json

from . import assistant_repository as repository


COMMANDS = [
    "assistant-ready",
    "assistant-claim",
    "assistant-context",
    "assistant-plan",
    "assistant-observation",
    "assistant-action",
    "assistant-complete",
    "assistant-defer",
    "assistant-deploy-claim",
    "assistant-deploy-result",
]


def handle_assistant_command(conn, config, command, incoming, now):
    if command == "assistant-deploy-claim":
        from .assistant_proposals import claim_project_deploy

        return claim_project_deploy(conn, config, now)
    if command == "assistant-deploy-result":
        from .assistant_proposals import complete_project_deploy

        return complete_project_deploy(conn, config, incoming, now)
    if command == "assistant-ready":
        return {"ready": repository.assistant_ready(conn, config, now)}
    if command == "assistant-claim":
        claim = repository.claim_assistant_task(conn, config, now)
        return claim.model_dump(mode="json") if claim else None
    claim = repository.AssistantTaskClaim.model_validate_json(json.dumps(incoming["claim"]))
    saved = conn.execute(
        "SELECT settings,owner_id FROM assistant_tasks WHERE task_id=%s", (claim.task_id,)
    ).fetchone()
    if not saved or saved[1] != config.owner_id:
        raise ValueError("unknown owner task")
    claim = claim.model_copy(
        update={"settings": repository.AssistantSettings.model_validate_json(json.dumps(saved[0]))}
    )
    if command == "assistant-context":
        repository.save_assistant_context(conn, claim, incoming["context"], now)
    elif command == "assistant-observation":
        repository.save_assistant_observation(conn, claim, incoming["observation"], now, config)
    elif command == "assistant-plan":
        repository.save_assistant_plan(
            conn, claim, incoming["plan"], incoming.get("usage", {}), now
        )
    elif command == "assistant-action":
        repository.save_assistant_action(conn, claim, incoming["key"], incoming["outcome"], now)
    elif command == "assistant-complete":
        repository.complete_assistant_task(
            conn, claim, incoming["result"], incoming.get("usage", {}), now, config
        )
    elif command == "assistant-defer":
        repository.defer_assistant_task(conn, claim, incoming["error_code"], now, config)
    else:
        raise ValueError("unsupported assistant operation")
    return {"accepted": True}
