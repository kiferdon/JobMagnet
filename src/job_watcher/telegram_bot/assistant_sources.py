"""Explicit recorded owner review before a new source can become deployable."""

import json
from uuid import uuid4
from psycopg.types.json import Jsonb

from job_watcher.contracts.assistant import AssistantPlan, SourceAction
from .assistant_repository import AssistantTaskClaim, _lease


def _saved_source(conn, claim, config, raw, now):
    _lease(conn, claim, now)
    plan = AssistantPlan.model_validate_json(
        json.dumps(
            conn.execute(
                "SELECT plan FROM assistant_tasks WHERE task_id=%s", (claim.task_id,)
            ).fetchone()[0]
        )
    )
    if claim.owner_id != config.owner_id:
        raise ValueError("Wrong source owner")
    action = next(
        (a for a in plan.actions if a.key == raw["key"] and a.kind == "propose_source"), None
    )
    if action is None or action.model_dump(mode="json") != raw:
        raise ValueError("Source action differs from saved plan")
    return action


def source_review_prerequisite(conn, config, arguments, now):
    claim = AssistantTaskClaim.model_validate_json(json.dumps(arguments["claim"]))
    action = _saved_source(conn, claim, config, arguments["action"], now)
    token = str(uuid4())
    conn.execute(
        "INSERT INTO assistant_tokens VALUES(%s,%s,%s,%s,%s,%s,%s)",
        (
            token,
            config.owner_id,
            config.destination_chat_id,
            config.notification_bot_id,
            "source_review",
            Jsonb({"action": action.model_dump(mode="json"), "task_id": str(claim.task_id)}),
            now,
        ),
    )
    return {
        "state": "needs_clarification",
        "text": "Before monitoring "
        + action.address
        + ", review whether its content may be collected and processed by AI using your Telegram account. Confirm only after completing that review. This records your confirmation and prepares a proposal; it does not grant access, join a channel, read history or activate collection. Inaccessible/protected sources remain blocked.",
        "reply_markup": {
            "inline_keyboard": [
                [{"text": "I reviewed collection and AI use", "callback_data": "c:" + token}]
            ]
        },
    }


def source_review_proof(conn, config, arguments, now):
    claim = AssistantTaskClaim.model_validate_json(json.dumps(arguments["claim"]))
    action = _saved_source(conn, claim, config, arguments["action"], now)
    if action.review_confirmation_id is None:
        return {"confirmed": False}
    row = conn.execute(
        "SELECT target FROM assistant_tokens WHERE token=%s AND action='source_review' AND owner_id=%s AND chat_id=%s AND bot_id=%s",
        (
            str(action.review_confirmation_id),
            config.owner_id,
            config.destination_chat_id,
            config.notification_bot_id,
        ),
    ).fetchone()
    receipt = conn.execute(
        "SELECT text_body FROM assistant_receipts WHERE update_id=%s AND owner_id=%s",
        (claim.update_id, config.owner_id),
    ).fetchone()
    return {
        "confirmed": bool(
            row
            and receipt
            and receipt[0] == "source-review:" + str(action.review_confirmation_id)
            and row[0]["action"]["address"] == action.address
        )
    }


def accept_source_review(conn, update, config, target, token, now):
    from .assistant import queue_direct_plan

    action = SourceAction.model_validate_json(
        json.dumps({**target["action"], "review_confirmation_id": token})
    )
    return queue_direct_plan(
        conn, update, config, AssistantPlan(actions=[action]), "source-review:" + token, now
    )
