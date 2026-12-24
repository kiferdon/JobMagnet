"""Exact-target conversational revisions, gated on their new CV preferences."""

import json
from psycopg.types.json import Jsonb

from job_watcher.contracts.assistant import AssistantPlan
from .preparation_repository import session_row, request_draft


def request_assistant_revision(conn, claim, action, config, now):
    row = conn.execute(
        "SELECT plan,cancel_requested FROM assistant_tasks WHERE task_id=%s", (claim.task_id,)
    ).fetchone()
    if row[1]:
        return {
            "state": "cancelled",
            "text": "CV revision cancelled before generation; already applied preferences remain saved.",
        }
    plan = AssistantPlan.model_validate_json(json.dumps(row[0]))
    cv_keys = [
        entry.key
        for entry in plan.actions
        if entry.kind == "change_preference" and entry.domain == "cv"
    ]
    for key in cv_keys:
        result = conn.execute(
            "SELECT outcome FROM assistant_actions WHERE task_id=%s AND action_key=%s",
            (claim.task_id, key),
        ).fetchone()[0]
        if result is None or result.get("state") == "pending":
            return {
                "state": "pending",
                "deferred": True,
                "text": "The CV revision is waiting for its presentation preferences to activate.",
            }
    session = session_row(conn, action.session_id, config, lock=True)
    if not session or session["current_job_id"] != action.job_id:
        raise ValueError(
            "The referenced CV is no longer current. Please identify which revision to change; no newer CV was overwritten."
        )
    if session["generation_state"] not in {
        "ready",
        "failed",
        "waiting_information",
        "waiting_access",
    }:
        raise ValueError(
            "This CV already has an active generation. Your new request has not started another one."
        )
    request = request_draft(
        conn,
        action.session_id,
        config,
        now,
        instructions=action.instructions,
        new_revision=True,
        refresh_preferences=True,
    )
    return {
        "state": "applied",
        "text": f"CV revision {request.revision} queued using its saved confirmed experience and the current presentation preferences.",
        "job_id": str(request.job_id),
        "revision": request.revision,
    }


def resume_deferred_revisions(conn, task_id, config, now):
    from .assistant_repository import AssistantTaskClaim
    from datetime import timedelta
    from uuid import uuid4

    row = conn.execute(
        "SELECT plan,settings,update_id,cancel_requested FROM assistant_tasks WHERE task_id=%s",
        (task_id,),
    ).fetchone()
    if not row or row[0] is None:
        return
    plan = AssistantPlan.model_validate_json(json.dumps(row[0]))
    for action in plan.actions:
        if action.kind != "revise_cv":
            continue
        previous = conn.execute(
            "SELECT outcome FROM assistant_actions WHERE task_id=%s AND action_key=%s FOR UPDATE",
            (task_id, action.key),
        ).fetchone()[0]
        if not previous or not previous.get("deferred"):
            continue
        claim = AssistantTaskClaim.model_validate_json(
            json.dumps(
                {
                    "task_id": str(task_id),
                    "update_id": row[2],
                    "owner_id": config.owner_id,
                    "token": str(uuid4()),
                    "lease_until": (now + timedelta(seconds=600)).isoformat(),
                    "settings": row[1],
                    "text": "",
                }
            )
        )
        try:
            outcome = request_assistant_revision(conn, claim, action, config, now)
        except ValueError as error:
            outcome = {"state": "failed", "text": str(error)[:1000]}
        conn.execute(
            "UPDATE assistant_actions SET state=%s,outcome=%s WHERE task_id=%s AND action_key=%s",
            (outcome["state"], Jsonb(outcome), task_id, action.key),
        )
