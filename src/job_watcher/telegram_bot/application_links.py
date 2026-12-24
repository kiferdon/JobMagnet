"""Durable scoped source requests and updates of the existing vacancy card."""

from datetime import timedelta
import json
from uuid import UUID, uuid4
from psycopg.types.json import Jsonb
from job_watcher.contracts.application_links import ApplicationLinkRequest, ApplicationLinkResolved
from job_watcher.contracts.events import EventEnvelope
from job_watcher.infrastructure.outbox import enqueue_event
from .control import binding_matches
from .interaction_cleanup import interaction_lock


def request_link(conn, config, payload, origin_part, now, *, session=None):
    interaction_lock(conn)
    if not binding_matches(conn, config):
        raise ValueError("owner_binding_required")
    from job_watcher.web_reader.hirify_normalization import hirify_job_id

    url = payload.get("application_url")
    if hirify_job_id(url or "") is None:
        return None
    context = conn.execute(
        "SELECT payload FROM application_contexts WHERE vacancy_id=%s AND vacancy_version=%s",
        (payload["vacancy_id"], payload["vacancy_version"]),
    ).fetchone()
    if context and context[0].get("original_url"):
        return None
    existing = conn.execute(
        """SELECT payload,result,prompt_part_id,session_id FROM application_link_requests WHERE owner_id=%s AND vacancy_id=%s AND vacancy_version=%s
        AND canonical_url=%s AND requested_at>%s ORDER BY requested_at DESC LIMIT 1""",
        (
            config.owner_id,
            payload["vacancy_id"],
            payload["vacancy_version"],
            url,
            now - timedelta(days=1),
        ),
    ).fetchone()
    if existing:
        if session:
            active = (
                conn.execute(
                    "SELECT cleanup_requested_at FROM outbound_parts WHERE part_id=%s",
                    (existing[2],),
                ).fetchone()
                if existing[2]
                else None
            )
            if not active or active[0] is not None or existing[3] != session["session_id"]:
                if active and active[0] is None:
                    from .interaction_cleanup import retire_part

                    retire_part(conn, existing[2], config, now)
                prompt = _source_prompt(conn, session, config, now)
                request_id = existing[0]["request_id"]
                conn.execute(
                    "UPDATE application_link_requests SET session_id=%s,prompt_part_id=%s WHERE request_id=%s",
                    (session["session_id"], prompt, request_id),
                )
                if existing[1]:
                    _complete_source_prompt(
                        conn,
                        ApplicationLinkResolved.model_validate_json(json.dumps(existing[1])),
                        config,
                        session["session_id"],
                        prompt,
                        now,
                    )
        return ApplicationLinkRequest.model_validate_json(json.dumps(existing[0]))
    request = ApplicationLinkRequest(
        request_id=uuid4(),
        owner_id=config.owner_id,
        vacancy_id=UUID(str(payload["vacancy_id"])),
        vacancy_version=payload["vacancy_version"],
        canonical_url=url,
        requested_at=now,
    )
    prompt = None
    if session:
        prompt = _source_prompt(conn, session, config, now)
    conn.execute(
        """INSERT INTO application_link_requests(request_id,owner_id,vacancy_id,vacancy_version,canonical_url,payload,requested_at,session_id,prompt_part_id)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            request.request_id,
            request.owner_id,
            request.vacancy_id,
            request.vacancy_version,
            url,
            Jsonb(request.model_dump(mode="json")),
            now,
            session["session_id"] if session else None,
            prompt,
        ),
    )
    enqueue_event(
        conn,
        "vacancy.application-link.requested",
        EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=now,
            correlation_id=request.request_id,
            payload=request,
        ),
    )
    return request


def _source_prompt(conn, session, config, now):
    from .preparation_repository import queue_text, action_button, session_reply_part

    return queue_text(
        conn,
        config,
        session["session_id"],
        "Finding the original application destination…",
        now,
        role="source",
        reply_part_id=session_reply_part(conn, session),
        markup={
            "inline_keyboard": [
                [
                    action_button(
                        conn, config, "Cancel", "dismiss", now, session_id=session["session_id"]
                    )
                ]
            ]
        },
    )


def cached_destination(conn, payload, owner_id=None):
    row = conn.execute(
        """SELECT result->>'destination_url' FROM application_link_requests
        WHERE canonical_url=%s AND result->>'status'='resolved' AND (%s::text IS NULL OR owner_id=%s)
        ORDER BY requested_at DESC LIMIT 1""",
        (payload.get("application_url"), owner_id, owner_id),
    ).fetchone()
    return row[0] if row else None


def source_button(conn, config, payload, part, now):
    from .preparation_repository import action_button
    from job_watcher.web_reader.hirify_normalization import hirify_job_id

    canonical = payload.get("application_url")
    if canonical and hirify_job_id(canonical) is None:
        return {"text": "Open vacancy", "url": canonical}

    url = cached_destination(conn, payload, config.owner_id)
    if not url:
        row = conn.execute(
            "SELECT payload FROM application_contexts WHERE vacancy_id=%s AND vacancy_version=%s",
            (payload["vacancy_id"], payload["vacancy_version"]),
        ).fetchone()
        url = row[0].get("original_url") if row else None
    if url:
        return {"text": "Open vacancy", "url": url}
    if not canonical:
        from .preparation_repository import publication_link

        url = publication_link(payload)
        return {"text": "Open vacancy", "url": url} if url else None
    return action_button(
        conn, config, "Open vacancy", "select_source", now, origin_part_id=part, target=payload
    )


def accept_link_result(conn, result, config, now):
    interaction_lock(conn)
    if result.owner_id != config.owner_id or not binding_matches(conn, config):
        return False
    row = conn.execute(
        "SELECT payload,result,session_id,prompt_part_id FROM application_link_requests WHERE request_id=%s AND owner_id=%s FOR UPDATE",
        (result.request_id, config.owner_id),
    ).fetchone()
    if (
        not row
        or row[0]
        != result.model_dump(mode="json", include=set(ApplicationLinkRequest.model_fields))
        or row[1] is not None
    ):
        return False
    conn.execute(
        "UPDATE application_link_requests SET result=%s WHERE request_id=%s",
        (Jsonb(result.model_dump(mode="json")), result.request_id),
    )
    if result.destination_url:
        parts = conn.execute(
            """SELECT p.part_id,p.reply_markup,p.state FROM outbound_parts p WHERE p.reply_markup IS NOT NULL AND p.operation='send'
            AND p.destination_chat_id=%s AND p.notification_bot_id=%s AND EXISTS(SELECT 1 FROM action_tokens a WHERE a.origin_part_id=p.part_id
                AND a.target->>'vacancy_id'=%s AND (a.target->>'vacancy_version')::bigint=%s)""",
            (
                config.destination_chat_id,
                config.notification_bot_id,
                str(result.vacancy_id),
                result.vacancy_version,
            ),
        ).fetchall()
        for part, markup, state in parts:
            buttons = [
                buttons
                for buttons in markup.get("inline_keyboard", [])
                if not any(b.get("text") == "Open vacancy" for b in buttons)
            ]
            buttons.append([{"text": "Open vacancy", "url": result.destination_url}])
            updated = {**markup, "inline_keyboard": buttons}
            if state == "pending":
                conn.execute(
                    "UPDATE outbound_parts SET reply_markup=%s WHERE part_id=%s",
                    (Jsonb(updated), part),
                )
            elif state in {"sent", "sending", "uncertain"}:
                _queue_card_edit(conn, config, part, updated, now)
    if row[3]:
        _complete_source_prompt(conn, result, config, row[2], row[3], now)
    return True


def _queue_card_edit(conn, config, part, markup, now):
    ident = uuid4()
    update_id = -(ident.int % (2**62) + 1)
    conn.execute("INSERT INTO bot_updates VALUES(%s,'source-card-update',%s)", (update_id, now))
    conn.execute(
        """INSERT INTO outbound_parts(part_id,bot_update_id,purpose,part_index,destination_chat_id,notification_bot_id,body,
        origin_event_id,correlation_id,next_attempt_at,created_at,parse_mode,reply_markup,operation,target_part_id)
        SELECT %s,%s,'control',0,destination_chat_id,notification_bot_id,body,%s,%s,%s,%s,parse_mode,%s,'edit',part_id FROM outbound_parts WHERE part_id=%s""",
        (ident, update_id, ident, ident, now, now, Jsonb(markup), part),
    )
    conn.execute(
        "UPDATE outbound_parts SET reply_markup=%s WHERE part_id=%s", (Jsonb(markup), part)
    )


def _complete_source_prompt(conn, result, config, session_id, prompt, now):
    from .preparation_repository import queue_text, action_button

    row = conn.execute(
        "SELECT state,cleanup_requested_at FROM outbound_parts WHERE part_id=%s", (prompt,)
    ).fetchone()
    if not row or row[1] is not None:
        return
    text = (
        "Original application destination is ready."
        if result.status == "resolved"
        else "Application destination could not be revealed ("
        + result.status
        + "). You can still open Hirify and use Show contacts."
    )
    if result.contact_text:
        text += "\n" + result.contact_text
    buttons = []
    if result.destination_url:
        buttons.append([{"text": "Open vacancy", "url": result.destination_url}])
    else:
        buttons.append([{"text": "View on Hirify", "url": result.canonical_url}])
    buttons.append([action_button(conn, config, "Done", "dismiss", now, session_id=session_id)])
    markup = {"inline_keyboard": buttons}
    if row[0] == "pending":
        conn.execute(
            "UPDATE outbound_parts SET body=%s,reply_markup=%s WHERE part_id=%s",
            (text, Jsonb(markup), prompt),
        )
        from .preparation_repository import bind_controls

        bind_controls(conn, prompt, markup)
    else:
        edit = queue_text(conn, config, session_id, text, now, role="source", markup=markup)
        conn.execute(
            "UPDATE outbound_parts SET operation='edit',target_part_id=%s WHERE part_id=%s",
            (prompt, edit),
        )
