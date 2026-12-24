"""Render rows the assistant read: a list, a digest preview or job cards.

Rendering never changes digest runs, members or schedule state.
"""

import json
from uuid import UUID

from job_watcher.contracts.assistant import AssistantPlan, SendJobCardAction, ShowResultsAction

from .assistant_repository import (
    AssistantTaskClaim,
    _lease,
    queue_task_reply,
    save_assistant_action,
)

LIST_LIMIT = 50
CARD_LIMIT = 10


def _saved_action(conn, claim, value):
    saved = conn.execute(
        "SELECT plan FROM assistant_tasks WHERE task_id=%s", (claim.task_id,)
    ).fetchone()[0]
    plan = AssistantPlan.model_validate_json(json.dumps(saved))
    matches = [a for a in plan.actions if a.key == value.get("key")]
    if len(matches) != 1 or matches[0].model_dump(mode="json") != value:
        raise ValueError("action differs from saved owner interpretation")
    if not isinstance(matches[0], ShowResultsAction):
        raise ValueError("unsupported result action")
    return matches[0]


def _vacancy_ids(records):
    ids = []
    for record in records:
        try:
            ident = str(UUID(str(record.get("vacancy_id"))))
        except ValueError:
            continue
        if ident not in ids:
            ids.append(ident)
    return ids


def _evaluations(conn, ids):
    rows = conn.execute(
        """SELECT h.vacancy_id::text,e.payload FROM evaluation_heads h
        JOIN evaluations e USING(vacancy_id,vacancy_version) WHERE h.vacancy_id=ANY(%s::uuid[])""",
        (ids,),
    ).fetchall()
    return dict(rows)


def _value(value):
    if isinstance(value, list):
        return ", ".join(str(v) for v in value) or "—"
    return "—" if value is None or value == "" else str(value)


def _render_list(conn, action, records, columns, truncated):
    from .preparation import vacancy_title

    limit = action.limit or LIST_LIMIT
    shown = records[:limit]
    evaluations = _evaluations(conn, _vacancy_ids(shown)) if "vacancy_id" in columns else {}
    chosen = [c for c in (action.columns or columns) if c in columns and c != "vacancy_id"]
    lines = [f"{action.title}: {len(records)} row{'s' if len(records) != 1 else ''}"]
    refs = []
    for number, record in enumerate(shown, 1):
        payload = evaluations.get(str(record.get("vacancy_id")))
        head = f"{number}."
        if payload:
            head += " " + vacancy_title(payload)
            refs.append(
                {
                    "vacancy_id": payload["vacancy_id"],
                    "vacancy_version": payload["vacancy_version"],
                    "url": payload.get("application_url"),
                    "title": vacancy_title(payload),
                }
            )
        details = "; ".join(f"{c}: {_value(record.get(c))}" for c in chosen)
        lines.append(head + ("\n" + details if details and payload else " " + details))
        if payload and payload.get("application_url"):
            lines.append(payload["application_url"])
    if not records:
        lines.append("No rows matched.")
    if len(records) > len(shown) or truncated:
        lines.append(
            "The result was cut to the row limit; ask for a narrower query to see the rest."
        )
    return {"state": "applied", "text": "\n".join(lines), "vacancy_refs": refs}


def _render_digest(conn, config, claim, action, records, truncated, now):
    from .digests import render_digest
    from .search_settings import routing_weights

    limit = action.limit or config.digest_schedule.max_entries
    ids = _vacancy_ids(records)
    evaluations = _evaluations(conn, ids[:limit])
    candidates = [evaluations[i] for i in ids[:limit] if i in evaluations]
    missing = len([i for i in ids[:limit] if i not in evaluations])
    body = render_digest(
        candidates,
        config,
        manual=True,
        weights=routing_weights(conn, config),
        title=action.title,
        empty="No vacancies matched this request.",
    )
    queue_task_reply(
        conn, config, claim.task_id, "results:" + action.key, body, now, parse_mode="HTML"
    )
    notes = [f"{action.title}: {len(candidates)} vacancies shown as a digest preview."]
    if missing:
        notes.append(f"{missing} vacancies were not delivered to the bot yet and are not shown.")
    if len(ids) > limit or truncated:
        notes.append(f"Only the first {limit} were included.")
    return {
        "state": "applied",
        "text": " ".join(notes),
        "vacancy_refs": [
            {"vacancy_id": p["vacancy_id"], "vacancy_version": p["vacancy_version"]}
            for p in candidates
        ],
    }


def _render_cards(conn, config, claim, action, records, now):
    from .assistant_cards import queue_assistant_job_card

    ids = _vacancy_ids(records)[: min(action.limit or CARD_LIMIT, CARD_LIMIT)]
    sent = []
    for number, ident in enumerate(ids):
        card = SendJobCardAction(
            key=f"{action.key[:30]}-c{number}", kind="send_job_card", vacancy_id=UUID(ident)
        )
        outcome = queue_assistant_job_card(conn, claim, card, config, now)
        if outcome.get("state") == "applied":
            sent.extend(outcome.get("vacancy_refs", []))
    return {
        "state": "applied",
        "text": f"{action.title}: sent {len(sent)} job card{'s' if len(sent) != 1 else ''}.",
        "vacancy_refs": sent,
    }


def show_results(conn, config, arguments, now):
    claim = AssistantTaskClaim.model_validate_json(json.dumps(arguments["claim"]))
    if claim.owner_id != config.owner_id:
        raise ValueError("wrong owner action")
    _lease(conn, claim, now)
    action = _saved_action(conn, claim, arguments["action"])
    previous = conn.execute(
        "SELECT outcome FROM assistant_actions WHERE task_id=%s AND action_key=%s",
        (claim.task_id, action.key),
    ).fetchone()
    if previous and previous[0] is not None:
        return previous[0]
    columns = [str(c) for c in arguments.get("columns", [])]
    records = [dict(zip(columns, row)) for row in arguments.get("rows", [])]
    truncated = bool(arguments.get("truncated"))
    if action.format in {"digest", "cards"} and "vacancy_id" not in columns:
        outcome = {
            "state": "failed",
            "text": f"{action.title}: a {action.format} needs a vacancy_id column in the read.",
        }
    elif action.format == "digest":
        outcome = _render_digest(conn, config, claim, action, records, truncated, now)
    elif action.format == "cards":
        outcome = _render_cards(conn, config, claim, action, records, now)
    else:
        outcome = _render_list(conn, action, records, columns, truncated)
    save_assistant_action(conn, claim, action.key, outcome, now)
    return outcome
