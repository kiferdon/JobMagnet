"""Explicit owner-requested cards, independent of automatic alert/digest state."""

import json

from psycopg.types.json import Jsonb

from job_watcher.domain.identity import normalize_job_url
from .assistant_repository import queue_task_reply
from .control import binding_matches
from .digests import EVALUATION
from .preparation import vacancy_title
from .preparation_repository import action_button, entry_keyboard, preferred_url
from .rendering import render_live_notification


def _resolve(conn, action, owner_id):
    if action.vacancy_id:
        if action.vacancy_version:
            return conn.execute(
                "SELECT payload FROM evaluations WHERE vacancy_id=%s AND vacancy_version=%s",
                (action.vacancy_id, action.vacancy_version),
            ).fetchall()
        return conn.execute(
            "SELECT e.payload FROM evaluation_heads h JOIN evaluations e USING(vacancy_id,vacancy_version) WHERE h.vacancy_id=%s",
            (action.vacancy_id,),
        ).fetchall()
    if action.query:
        return conn.execute(
            """SELECT e.payload FROM evaluation_heads h JOIN evaluations e USING(vacancy_id,vacancy_version)
            WHERE strpos(lower(concat_ws(' ',e.payload->'facts'->>'company',
                e.payload->'facts'->>'role',e.payload->'facts'->>'title')),lower(%s))>0
            ORDER BY h.vacancy_id LIMIT 6""",
            (action.query,),
        ).fetchall()
    # Compare normalized identifiers, including source and original application links.
    # Select only small URL metadata while searching, rather than every vacancy body.
    matches = []
    for ident, version, url, publications, original, resolved in conn.execute(
        """SELECT h.vacancy_id,h.vacancy_version,e.payload->>'application_url',
            e.payload->'publication_urls',c.payload->>'original_url',
            ARRAY(SELECT r.result->>'destination_url' FROM application_link_requests r
                WHERE r.owner_id=%s AND r.canonical_url=e.payload->>'application_url'
                AND r.result->>'status'='resolved')
        FROM evaluation_heads h JOIN evaluations e USING(vacancy_id,vacancy_version)
        LEFT JOIN application_contexts c USING(vacancy_id,vacancy_version)""",
        (owner_id,),
    ).fetchall():
        for candidate in [url, original, *(publications or []), *resolved]:
            if not candidate:
                continue
            try:
                same = normalize_job_url(candidate) == action.url
            except ValueError:
                continue
            if same:
                matches.append(
                    conn.execute(
                        "SELECT payload FROM evaluations WHERE vacancy_id=%s AND vacancy_version=%s",
                        (ident, version),
                    ).fetchone()
                )
                break
        if len(matches) == 6:
            break
    return matches


def queue_assistant_job_card(conn, claim, action, config, now):
    from .interaction_cleanup import interaction_lock

    interaction_lock(conn)
    if not binding_matches(conn, config):
        raise ValueError("Owner chat binding is required before sending a job card.")
    matches = _resolve(conn, action, config.owner_id)
    if len(matches) != 1:
        options = "\n".join(
            f"• {vacancy_title(payload)} — {payload.get('application_url') or payload['vacancy_id']}"
            for (payload,) in matches[:5]
        )
        return {
            "state": "needs_clarification",
            "text": (
                "Several saved jobs match. Which job should I send? Please provide its link.\n"
                + options
                if matches
                else "I could not find that saved job. Please provide its job link or a more specific company and title."
            ),
        }
    from .search_settings import routing_weights

    payload = matches[0][0]
    display_url = preferred_url(conn, payload)
    evaluation = EVALUATION.validate_json(json.dumps({**payload, "application_url": display_url}))
    parts = queue_task_reply(
        conn,
        config,
        claim.task_id,
        "card:" + action.key,
        render_live_notification(
            evaluation,
            config.timezone,
            config.match_thresholds,
            routing_weights(conn, config),
        ),
        now,
        parse_mode="HTML",
        entries=[payload],
    )
    origin = parts[-1]
    keyboard = {
        "inline_keyboard": [
            [entry_keyboard(conn, config, payload, origin, now)],
            [
                action_button(
                    conn,
                    config,
                    "Match feedback",
                    "select_feedback",
                    now,
                    origin_part_id=origin,
                    target=payload,
                )
            ],
        ]
    }
    if display_url:
        from .application_links import source_button, request_link

        button = source_button(conn, config, payload, origin, now)
        if button:
            keyboard["inline_keyboard"].append([button])
        request_link(conn, config, payload, origin, now)
    conn.execute(
        "UPDATE outbound_parts SET reply_markup=%s WHERE part_id=%s", (Jsonb(keyboard), origin)
    )
    return {
        "state": "applied",
        "text": "Job card queued with Prepare CV. Select the template and language, then Generate PDF to start CV generation.",
        "part_ids": [str(ident) for ident in parts],
        "vacancy_refs": [
            {"vacancy_id": payload["vacancy_id"], "vacancy_version": payload["vacancy_version"]}
        ],
    }
