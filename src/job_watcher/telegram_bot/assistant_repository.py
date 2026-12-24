"""Bot-owned durable conversation receipts, checkpoints and fenced work."""

from datetime import datetime, timedelta
import json
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL

from pydantic import Field
from psycopg.types.json import Jsonb

from job_watcher.config_assistant import AssistantSettings
from job_watcher.contracts.assistant import AssistantPlan
from job_watcher.contracts.base import WireModel
from job_watcher.domain.inference_budget import daily_budget_available
from job_watcher.infrastructure.jobs import LeaseLost, assert_lease


class AssistantTaskClaim(WireModel):
    task_id: UUID
    update_id: int
    owner_id: str
    token: UUID
    lease_until: datetime
    settings: AssistantSettings
    text: str = Field(repr=False)
    message_id: int | None = None
    reply_to_message_id: int | None = None
    parent_task_id: UUID | None = None
    context: dict | None = Field(default=None, repr=False)
    plan: AssistantPlan | None = Field(default=None, repr=False)
    outcomes: dict = Field(default_factory=dict, repr=False)
    observations: list = Field(default_factory=list, repr=False)


def queue_task_reply(
    conn, config, task_id, role, text, now, *, markup=None, parse_mode=None, entries=None
):
    from .rendering import split_notification
    from .rich_text import split_html_notification

    row = conn.execute(
        "SELECT update_id,owner_id FROM assistant_tasks WHERE task_id=%s", (task_id,)
    ).fetchone()
    if not row or row[1] != config.owner_id:
        raise ValueError("unknown owner task")
    conn.execute("SELECT update_id FROM bot_updates WHERE update_id=%s FOR UPDATE", (row[0],))
    base = conn.execute(
        "SELECT COALESCE(max(part_index),-1)+1 FROM outbound_parts WHERE bot_update_id=%s",
        (row[0],),
    ).fetchone()[0]
    split = split_html_notification if parse_mode == "HTML" else split_notification
    chunks = split(text, config.delivery_limits.max_utf16_units)
    ids = []
    for number, chunk in enumerate(chunks):
        key = f"{role}:{number}"
        old = conn.execute(
            "SELECT part_id FROM outbound_parts WHERE assistant_task_id=%s AND assistant_role=%s",
            (task_id, key),
        ).fetchone()
        if old:
            ids.append(old[0])
            continue
        ident = uuid4()
        conn.execute(
            """INSERT INTO outbound_parts(part_id,bot_update_id,purpose,part_index,destination_chat_id,
            notification_bot_id,body,origin_event_id,correlation_id,next_attempt_at,created_at,
            assistant_task_id,assistant_role,reply_markup,parse_mode,entry_map)
            VALUES(%s,%s,'control',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                ident,
                row[0],
                base + number,
                config.destination_chat_id,
                config.notification_bot_id,
                chunk,
                uuid5(NAMESPACE_URL, f"assistant:{task_id}:{key}"),
                task_id,
                now,
                now,
                task_id,
                key,
                Jsonb(markup) if markup and number == len(chunks) - 1 else None,
                parse_mode,
                Jsonb(entries) if entries else None,
            ),
        )
        ids.append(ident)
    return ids


def assistant_ready(conn, config, now):
    if not config.assistant.enabled:
        return False
    return bool(
        conn.execute(
            "SELECT 1 FROM assistant_tasks WHERE owner_id=%s AND state IN ('queued','waiting_access') AND next_attempt_at<=%s AND NOT cancel_requested LIMIT 1",
            (config.owner_id, now),
        ).fetchone()
    )


def _lease(conn, claim, now):
    row = conn.execute(
        "SELECT lease_token,lease_until,state,owner_id,cancel_requested FROM assistant_tasks WHERE task_id=%s FOR UPDATE",
        (claim.task_id,),
    ).fetchone()
    if not row or row[2] not in {"interpreting", "preparing"} or row[3] != claim.owner_id:
        raise LeaseLost("assistant task lease lost")
    assert_lease(row[0], row[1], claim.token, now)
    if row[4]:
        raise LeaseLost("assistant task cancelled")


def claim_assistant_task(conn, config, now):
    from job_watcher.infrastructure.runtime_control import draining

    if draining(conn):
        return None
    options = config.assistant
    if not options.enabled:
        return None
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('assistant-claim'))")
    conn.execute(
        "UPDATE assistant_tasks SET state=CASE WHEN cancel_requested THEN 'cancelled' ELSE 'queued' END,lease_token=NULL,lease_until=NULL WHERE state IN ('interpreting','preparing') AND lease_until<=%s",
        (now,),
    )
    if conn.execute(
        "SELECT 1 FROM assistant_tasks WHERE owner_id=%s AND state IN ('interpreting','preparing')",
        (config.owner_id,),
    ).fetchone():
        return None
    row = conn.execute(
        """SELECT t.task_id,t.update_id,t.settings,t.context,t.plan,t.parent_task_id,t.attempt_count,
        r.text_body,r.message_id,r.reply_to_message_id,t.observations FROM assistant_tasks t JOIN assistant_receipts r USING(update_id)
        WHERE t.owner_id=%s AND t.state IN ('queued','waiting_access') AND t.next_attempt_at<=%s AND NOT t.cancel_requested
        ORDER BY t.created_at,t.update_id FOR UPDATE OF t SKIP LOCKED LIMIT 1""",
        (config.owner_id, now),
    ).fetchone()
    if not row:
        return None
    settings = AssistantSettings.model_validate_json(json.dumps(row[2]))
    if row[6] >= settings.max_attempts:
        conn.execute(
            "UPDATE assistant_tasks SET state='failed',error_code='assistant_attempts_exhausted',updated_at=%s WHERE task_id=%s",
            (now, row[0]),
        )
        queue_task_reply(
            conn,
            config,
            row[0],
            "failed",
            "I could not finish this request after repeated failures. Your request is saved; send a new message to retry.",
            now,
        )
        return None
    reserve = settings.max_input_characters * 2 + 4096
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    used = conn.execute(
        """SELECT count(*),COALESCE(sum(CASE WHEN input_tokens IS NULL OR output_tokens IS NULL
        THEN reserved_tokens ELSE input_tokens+output_tokens END),0) FROM assistant_usage
        WHERE started_at>=%s AND started_at<%s AND (error_code IS NULL OR error_code NOT IN ('codex_chatgpt_login_required','codex_unavailable'))""",
        (day, day + timedelta(days=1)),
    ).fetchone()
    if not row[4] and not daily_budget_available(
        *used, options.daily_request_limit, options.daily_token_budget, reserve
    ):
        conn.execute(
            "UPDATE assistant_tasks SET state='waiting_access',error_code='assistant_daily_budget',next_attempt_at=%s WHERE task_id=%s",
            (day + timedelta(days=1), row[0]),
        )
        queue_task_reply(
            conn,
            config,
            row[0],
            f"budget-{day.date()}",
            "Your request is saved and waiting for the configured model allowance to reset.",
            now,
        )
        return None
    token, until = uuid4(), now + timedelta(seconds=settings.lease_seconds)
    conn.execute(
        "UPDATE assistant_tasks SET state=%s,lease_token=%s,lease_until=%s,attempt_count=attempt_count+1,updated_at=%s WHERE task_id=%s",
        ("preparing" if row[4] else "interpreting", token, until, now, row[0]),
    )
    if not row[4]:
        conn.execute(
            "INSERT INTO assistant_usage(token,task_id,started_at,reserved_tokens) VALUES(%s,%s,%s,%s)",
            (token, row[0], now, reserve),
        )
    outcomes = dict(
        conn.execute(
            "SELECT action_key,outcome FROM assistant_actions WHERE task_id=%s AND outcome IS NOT NULL",
            (row[0],),
        ).fetchall()
    )
    return AssistantTaskClaim.model_validate_json(
        json.dumps(
            dict(
                task_id=str(row[0]),
                update_id=row[1],
                owner_id=config.owner_id,
                token=str(token),
                lease_until=until.isoformat(),
                settings=settings.model_dump(mode="json"),
                text=row[7],
                message_id=row[8],
                reply_to_message_id=row[9],
                parent_task_id=str(row[5]) if row[5] else None,
                context=row[3],
                plan=row[4],
                outcomes=outcomes,
                observations=row[10] or [],
            )
        )
    )


def save_assistant_context(conn, claim, context, now):
    _lease(conn, claim, now)
    if len(json.dumps(context).encode()) > 300000:
        raise ValueError("assistant context exceeds limit")
    conn.execute(
        "UPDATE assistant_tasks SET context=COALESCE(context,%s),lease_until=%s WHERE task_id=%s",
        (Jsonb(context), now + timedelta(seconds=claim.settings.lease_seconds), claim.task_id),
    )


MAX_OBSERVATION_BYTES = 1000000  # Six rounds of at most 120,000 characters each.


def save_assistant_observation(conn, claim, value, now, config=None):
    """Append one completed read round; a retried identical round is accepted once."""
    _lease(conn, claim, now)
    if not isinstance(value, dict) or not isinstance(value.get("reads"), list):
        raise ValueError("invalid assistant observation")
    saved = conn.execute(
        "SELECT observations,plan FROM assistant_tasks WHERE task_id=%s", (claim.task_id,)
    ).fetchone()
    if saved[1] is not None:
        raise ValueError("assistant interpretation already checkpointed")
    observations = saved[0] or []
    index = value.get("round")
    if type(index) is not int or index < 0 or index > len(observations):
        raise ValueError("assistant observation out of order")
    if index < len(observations):
        if observations[index] != value:
            raise ValueError("assistant observation already checkpointed")
        return
    if index >= claim.settings.max_read_rounds:
        raise ValueError("assistant read rounds exhausted")
    if len(json.dumps(observations + [value]).encode()) > MAX_OBSERVATION_BYTES:
        raise ValueError("assistant observations exceed limit")
    conn.execute(
        "UPDATE assistant_tasks SET observations=observations||%s,lease_until=%s,updated_at=%s WHERE task_id=%s",
        (
            Jsonb([value]),
            now + timedelta(seconds=claim.settings.lease_seconds),
            now,
            claim.task_id,
        ),
    )
    if config and index == 0:
        purposes = [str(r.get("purpose", ""))[:200] for r in value["reads"] if r.get("purpose")]
        queue_task_reply(
            conn,
            config,
            claim.task_id,
            "reading",
            "Reading data: " + "; ".join(purposes[:5]) if purposes else "Reading data.",
            now,
        )


def _usage(conn, claim, usage, now):
    values = [usage.get(key) for key in ["input_tokens", "output_tokens", "cached_input_tokens"]]
    values = [v if type(v) is int and v >= 0 else None for v in values]
    conn.execute(
        "UPDATE assistant_usage SET completed_at=%s,input_tokens=%s,output_tokens=%s,cached_input_tokens=%s WHERE token=%s AND completed_at IS NULL",
        (now, *values, claim.token),
    )


def save_assistant_plan(conn, claim, value, usage, now):
    _lease(conn, claim, now)
    plan = AssistantPlan.model_validate_json(json.dumps(value))
    old = conn.execute(
        "SELECT plan FROM assistant_tasks WHERE task_id=%s", (claim.task_id,)
    ).fetchone()[0]
    data = plan.model_dump(mode="json")
    if old is not None and old != data:
        raise ValueError("assistant interpretation already checkpointed")
    provenance = dict(
        requested_model=claim.settings.model,
        reasoning=claim.settings.reasoning,
        prompt_version="assistant-v1",
        requested_at=now.isoformat(),
    )
    conn.execute(
        "UPDATE assistant_tasks SET plan=%s,state='preparing',provenance=%s,lease_until=%s WHERE task_id=%s",
        (
            Jsonb(data),
            Jsonb(provenance),
            now + timedelta(seconds=claim.settings.lease_seconds),
            claim.task_id,
        ),
    )
    for action in plan.actions:
        conn.execute(
            "INSERT INTO assistant_actions(task_id,action_key,kind) VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
            (claim.task_id, action.key, action.kind),
        )
    _usage(conn, claim, usage, now)


def save_assistant_action(conn, claim, key, outcome, now):
    _lease(conn, claim, now)
    row = conn.execute(
        "SELECT state,outcome FROM assistant_actions WHERE task_id=%s AND action_key=%s FOR UPDATE",
        (claim.task_id, key),
    ).fetchone()
    if not row:
        raise ValueError("unknown assistant action")
    if row[1] is not None:
        if row[1] != outcome and not (
            outcome.get("state") == "pending"
            and row[1].get("state") in {"applied", "failed", "cancelled", "needs_clarification"}
        ):
            raise ValueError("assistant action already settled")
        return
    conn.execute(
        "UPDATE assistant_actions SET state=%s,outcome=%s WHERE task_id=%s AND action_key=%s",
        (outcome.get("state", "applied"), Jsonb(outcome), claim.task_id, key),
    )
    conn.execute(
        "UPDATE assistant_tasks SET lease_until=%s WHERE task_id=%s",
        (now + timedelta(seconds=claim.settings.lease_seconds), claim.task_id),
    )


def complete_assistant_task(conn, claim, result, usage, now, config=None):
    _lease(conn, claim, now)
    if result.get("actions"):
        from job_watcher.assistant.actions import summarize_outcomes

        durable = dict(
            conn.execute(
                "SELECT action_key,outcome FROM assistant_actions WHERE task_id=%s AND outcome IS NOT NULL",
                (claim.task_id,),
            ).fetchall()
        )
        result = summarize_outcomes(durable, result.get("question"))
    state = result.get("state", "applied")
    if state not in {
        "applied",
        "needs_clarification",
        "partially_failed",
        "ready_to_deploy",
        "applying",
        "failed",
    }:
        raise ValueError("invalid assistant completion")
    conn.execute(
        "UPDATE assistant_tasks SET state=%s,result=%s,question=%s,lease_token=NULL,lease_until=NULL,updated_at=%s WHERE task_id=%s",
        (state, Jsonb(result), result.get("question"), now, claim.task_id),
    )
    if claim.parent_task_id:
        from .assistant import is_short_confirmation

        mutated = conn.execute(
            "SELECT 1 FROM assistant_actions WHERE task_id=%s AND kind NOT IN ('answer','runtime_status','query_matches','record_task_brief','read_data','show_results') LIMIT 1",
            (claim.task_id,),
        ).fetchone()
        if mutated or is_short_confirmation(claim.text):
            conn.execute(
                "UPDATE assistant_tasks SET state='resolved',updated_at=%s WHERE task_id=%s AND owner_id=%s AND state='needs_clarification'",
                (now, claim.parent_task_id, claim.owner_id),
            )
    _usage(conn, claim, usage, now)
    if config and result.get("text"):
        queue_task_reply(
            conn,
            config,
            claim.task_id,
            "result",
            result["text"],
            now,
            markup=result.get("reply_markup"),
        )


def defer_assistant_task(conn, claim, code, now, config=None):
    import re

    _lease(conn, claim, now)
    if not re.fullmatch(r"[a-z0-9_]{1,100}", code):
        code = "assistant_failed"
    access = code in {"codex_quota", "codex_chatgpt_login_required", "assistant_daily_budget"}
    conn.execute(
        "UPDATE assistant_tasks SET state=%s,error_code=%s,next_attempt_at=%s,lease_token=NULL,lease_until=NULL,attempt_count=attempt_count-%s,updated_at=%s WHERE task_id=%s",
        (
            "waiting_access" if access else "queued",
            code,
            now + timedelta(seconds=3600 if access else 30),
            int(access),
            now,
            claim.task_id,
        ),
    )
    conn.execute(
        "UPDATE assistant_usage SET completed_at=%s,error_code=%s WHERE token=%s AND completed_at IS NULL",
        (now, code, claim.token),
    )
    if config:
        queue_task_reply(
            conn,
            config,
            claim.task_id,
            "wait-" + code,
            "Your request is saved. I’m waiting for model access."
            if access
            else "Your request is saved. I’ll retry after a temporary processing failure.",
            now,
        )
