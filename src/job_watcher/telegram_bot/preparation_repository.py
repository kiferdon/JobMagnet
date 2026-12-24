"""Bot-owned immutable selections, private actions and preparation requests."""

import json
import secrets
from uuid import uuid4
from psycopg.types.json import Jsonb
from job_watcher.contracts.applications import (
    ApplicationContext,
    ApplicationContextV2,
    DraftRequest,
    DraftRequestV2,
    DraftRequestV3,
    DraftRequestV4,
    OwnerAnswer,
    parse_draft_request,
)
from job_watcher.contracts.events import (
    EventEnvelope,
    EventEnvelopeV2,
    EventEnvelopeV3,
    EventEnvelopeV4,
)
from job_watcher.infrastructure.outbox import enqueue_event
from .preparation import selector_parts, select_template, vacancy_title


def catalog(conn, config):
    row = conn.execute(
        "SELECT templates FROM resume_catalog WHERE owner_id=%s", (config.owner_id,)
    ).fetchone()
    return row[0] if row else []


def last_successful_job(conn, session_id):
    return conn.execute(
        "SELECT job_id,revision FROM preparation_jobs WHERE session_id=%s "
        "AND result IS NOT NULL ORDER BY revision DESC LIMIT 1",
        (session_id,),
    ).fetchone()


def action(conn, config, name, now, *, session_id=None, origin_part_id=None, target=None):
    token = secrets.token_urlsafe(18)
    conn.execute(
        "INSERT INTO action_tokens VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            token,
            config.owner_id,
            config.destination_chat_id,
            config.notification_bot_id,
            name,
            session_id,
            origin_part_id,
            Jsonb(target or {}),
            now,
        ),
    )
    return "a:" + token


def action_button(conn, config, label, name, now, **kwargs):
    return {"text": label[:60], "callback_data": action(conn, config, name, now, **kwargs)}


def preferred_url(conn, payload):
    from .application_links import cached_destination

    resolved = cached_destination(conn, payload)
    if resolved:
        return resolved
    row = conn.execute(
        "SELECT payload FROM application_contexts WHERE vacancy_id=%s AND vacancy_version=%s",
        (payload["vacancy_id"], payload["vacancy_version"]),
    ).fetchone()
    return (
        (row[0].get("original_url") if row else None)
        or payload.get("application_url")
        or publication_link(payload)
    )


def publication_link(payload):
    """The source post, for a vacancy without an application link (a Telegram post)."""
    from job_watcher.contracts.company import public_web_url

    return next(
        (link for link in payload.get("publication_urls") or [] if public_web_url(link)), None
    )


def entry_keyboard(conn, config, payload, part_id, now, *, ordinal=None):
    label = (f"{ordinal}. " if ordinal else "") + vacancy_title(payload)
    return action_button(
        conn,
        config,
        label if ordinal else "Prepare CV",
        "select",
        now,
        origin_part_id=part_id,
        target={k: v for k, v in payload.items() if k != "selector_ordinal"},
    )


def plan_selector_parts(
    conn, snapshot, config, now, *, manual=False, bot_update_id=None, run_id=None
):
    ident = uuid4()
    candidates = snapshot["members"]
    conn.execute(
        "INSERT INTO selector_snapshots VALUES(%s,%s,%s,%s)", (ident, manual, Jsonb(snapshot), now)
    )
    display = [{**p, "application_url": preferred_url(conn, p)} for p in candidates]
    by_id = {(p["vacancy_id"], p["vacancy_version"]): p for p in candidates}
    # A planned digest renders with the weights it was selected with.
    if "weights" in snapshot:
        weights = snapshot["weights"]
    else:
        from .search_settings import routing_weights

        weights = routing_weights(conn, config)
    chunks = selector_parts(display, config, manual=manual, weights=weights)
    ids = []
    for index, (body, entries) in enumerate(chunks):
        part_id = uuid4()
        ids.append(part_id)
        entries = [
            {
                **by_id[(p["vacancy_id"], p["vacancy_version"])],
                "selector_ordinal": p["selector_ordinal"],
            }
            for p in entries
        ]
        keyboard = {
            "inline_keyboard": [
                [entry_keyboard(conn, config, p, part_id, now, ordinal=p["selector_ordinal"])]
                for p in entries
            ]
        }
        suffix = f"\n<i>[Digest {ident.hex[:12]} {index + 1}/{len(chunks)}]</i>"
        conn.execute(
            """INSERT INTO outbound_parts(part_id,digest_run_id,bot_update_id,purpose,part_index,destination_chat_id,notification_bot_id,body,origin_event_id,correlation_id,next_attempt_at,created_at,parse_mode,reply_markup,entry_map)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'HTML',%s,%s)""",
            (
                part_id,
                run_id,
                bot_update_id,
                "control" if manual else "digest",
                index,
                config.destination_chat_id,
                config.notification_bot_id,
                body + suffix,
                ident,
                ident,
                now,
                now,
                Jsonb(keyboard),
                Jsonb(entries),
            ),
        )
    return ids


def session_row(conn, session_id, config, *, lock=False):
    if lock:
        from .interaction_cleanup import interaction_lock

        interaction_lock(conn)
    from psycopg.rows import dict_row

    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            "SELECT * FROM preparation_sessions WHERE session_id=%s AND owner_id=%s AND destination_chat_id=%s AND notification_bot_id=%s"
            + (" FOR UPDATE" if lock else ""),
            (session_id, config.owner_id, config.destination_chat_id, config.notification_bot_id),
        )
        row = cursor.fetchone()
    if row is None:
        raise ValueError("preparation_not_found")
    return row


def prepare_vacancy(
    conn, config, vacancy_id, version, origin_part_id, now, *, evaluation=None, show_anchor=True
):
    from .interaction_cleanup import interaction_lock

    interaction_lock(conn)
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('preparation-session'))")
    old = conn.execute(
        "SELECT session_id FROM preparation_sessions WHERE owner_id=%s AND destination_chat_id=%s AND notification_bot_id=%s AND vacancy_id=%s AND vacancy_version=%s AND origin_part_id IS NOT DISTINCT FROM %s",
        (
            config.owner_id,
            config.destination_chat_id,
            config.notification_bot_id,
            vacancy_id,
            version,
            origin_part_id,
        ),
    ).fetchone()
    if old:
        if show_anchor and panel_retired(conn, old[0]):
            plan_preparation_update(conn, old[0], config, now, force_new=True)
        return old[0]
    if evaluation is None:
        row = conn.execute(
            "SELECT payload FROM evaluations WHERE vacancy_id=%s AND vacancy_version=%s",
            (vacancy_id, version),
        ).fetchone()
        if not row:
            raise ValueError("vacancy_snapshot_unavailable")
        evaluation = row[0]
    language = (
        "ru"
        if re_russian(
            evaluation.get("facts", {}).get("role")
            or evaluation.get("facts", {}).get("title")
            or ""
        )
        else "en"
    )
    from .search_settings import routing_weights

    selected, reason = select_template(
        catalog(conn, config),
        evaluation,
        language,
        thresholds=config.match_thresholds,
        weights=routing_weights(conn, config),
    )
    ident = uuid4()
    conn.execute(
        """INSERT INTO preparation_sessions(session_id,short_id,owner_id,destination_chat_id,notification_bot_id,vacancy_id,vacancy_version,evaluation,origin_part_id,template_id,template_version,language,selection_reason,created_at)
    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            ident,
            ident.hex[:12],
            config.owner_id,
            config.destination_chat_id,
            config.notification_bot_id,
            vacancy_id,
            version,
            Jsonb(evaluation),
            origin_part_id,
            selected["template_id"] if selected else None,
            selected["version"] if selected else None,
            language,
            reason,
            now,
        ),
    )
    if show_anchor:
        plan_preparation_update(conn, ident, config, now, force_new=True)
    return ident


def re_russian(text):
    return any("а" <= c.casefold() <= "я" for c in text)


def session_keyboard(conn, row, config, now, *, selection_only=False):
    ident = row["session_id"]
    buttons = []
    # One button per template; the language buttons pick its variant.
    for template_id in dict.fromkeys(item["template_id"] for item in catalog(conn, config)):
        buttons.append(
            [
                action_button(
                    conn,
                    config,
                    ("✓ " if template_id == row["template_id"] else "") + template_id,
                    "template",
                    now,
                    session_id=ident,
                    target={"template_id": template_id},
                )
            ]
        )
    buttons.append(
        [
            action_button(
                conn,
                config,
                ("✓ " if row["language"] == language else "") + label,
                "language",
                now,
                session_id=ident,
                target={"language": language},
            )
            for language, label in (("en", "English"), ("ru", "Русский"))
        ]
    )
    if selection_only:
        return {"inline_keyboard": buttons}
    buttons.append([action_button(conn, config, "Close panel", "dismiss", now, session_id=ident)])
    if row["generation_state"] == "draft" and row["template_id"]:
        buttons.append(
            [action_button(conn, config, "Generate PDF", "generate", now, session_id=ident)]
        )
    if not selection_only and row["generation_state"] == "ready" and row["result"]:
        from .preparation_actions import result_keyboard

        return result_keyboard(conn, config, row, row["current_job_id"], now)
    if row["generation_state"] in {"failed", "waiting_information", "waiting_access"}:
        from .resume_questions import unanswered_questions

        buttons.append(
            [
                action_button(
                    conn,
                    config,
                    "Edit requested changes",
                    "revision",
                    now,
                    session_id=ident,
                    target={"job_id": str(row["current_job_id"])},
                )
            ]
        )
        previous = last_successful_job(conn, ident)
        if previous:
            buttons.append(
                [
                    action_button(
                        conn,
                        config,
                        f"Retrieve last PDF (revision {previous[1]})",
                        "retrieve",
                        now,
                        session_id=ident,
                        target={"job_id": str(previous[0])},
                    )
                ]
            )
        if unanswered_questions(conn, row):
            buttons.append(
                [
                    action_button(
                        conn,
                        config,
                        "Answer questions",
                        "answer_questions",
                        now,
                        session_id=ident,
                        target={"job_id": str(row["current_job_id"])},
                    )
                ]
            )
        for name, label in [
            ("retry", "Retry with saved details"),
            ("refresh", "Reload CV files and retry"),
        ]:
            if name == "retry" and (
                unanswered_questions(conn, row)
                or (row.get("details") or {}).get("error_code") == "writer_daily_budget"
            ):
                continue
            buttons.append(
                [
                    action_button(
                        conn,
                        config,
                        label,
                        name,
                        now,
                        session_id=ident,
                        target={"job_id": str(row["current_job_id"])},
                    )
                ]
            )
    url = preferred_url(conn, row["evaluation"])
    if url:
        buttons.append([{"text": "Open vacancy", "url": url}])
        canonical = row["evaluation"].get("application_url")
        if canonical and canonical != url:
            buttons.append([{"text": "Hirify page", "url": canonical}])
    head = conn.execute(
        "SELECT vacancy_version FROM evaluation_heads WHERE vacancy_id=%s", (row["vacancy_id"],)
    ).fetchone()
    if head and head[0] > row["vacancy_version"]:
        buttons.append(
            [
                action_button(
                    conn,
                    config,
                    f"Use latest vacancy v{head[0]}",
                    "latest",
                    now,
                    session_id=ident,
                    target={"version": head[0]},
                )
            ]
        )
    if not row["evaluation"].get("unassessed"):
        buttons.append(
            [action_button(conn, config, "Match feedback", "feedback", now, session_id=ident)]
        )
    applied = conn.execute(
        "SELECT applied FROM manual_applications WHERE owner_id=%s AND vacancy_id=%s",
        (config.owner_id, row["vacancy_id"]),
    ).fetchone()
    buttons.append(
        [
            action_button(
                conn,
                config,
                "Undo applied" if applied and applied[0] else "Mark applied",
                "undo_applied" if applied and applied[0] else "applied",
                now,
                session_id=ident,
            )
        ]
    )
    return {"inline_keyboard": buttons}


def queue_text(
    conn,
    config,
    session_id,
    body,
    now,
    *,
    role="notice",
    reply_part_id=None,
    markup=None,
    transient_group_id=None,
):
    part = uuid4()
    conn.execute(
        """INSERT INTO outbound_parts(part_id,purpose,part_index,destination_chat_id,notification_bot_id,body,origin_event_id,correlation_id,next_attempt_at,created_at,session_id,preparation_role,reply_part_id,reply_markup)
    VALUES(%s,'preparation',0,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            part,
            config.destination_chat_id,
            config.notification_bot_id,
            body,
            session_id,
            session_id,
            now,
            now,
            session_id,
            role,
            reply_part_id,
            Jsonb(markup) if markup else None,
        ),
    )
    if transient_group_id:
        conn.execute(
            "UPDATE outbound_parts SET transient_group_id=%s WHERE part_id=%s",
            (transient_group_id, part),
        )
    bind_controls(conn, part, markup)
    return part


def bind_controls(conn, part_id, markup):
    for row in (markup or {}).get("inline_keyboard", []):
        for button in row:
            data = button.get("callback_data", "")
            if data.startswith("a:"):
                conn.execute(
                    """UPDATE action_tokens a SET control_part_id=%s FROM outbound_parts p
                    WHERE a.token=%s AND p.part_id=%s AND a.control_part_id IS NULL AND a.session_id=p.session_id
                    AND a.destination_chat_id=p.destination_chat_id AND a.notification_bot_id=p.notification_bot_id""",
                    (part_id, data[2:], part_id),
                )


def panel_retired(conn, session_id):
    row = conn.execute(
        """SELECT p.part_id,p.cleanup_requested_at,p.state FROM preparation_sessions s
        LEFT JOIN outbound_parts p ON p.part_id=s.anchor_part_id WHERE s.session_id=%s""",
        (session_id,),
    ).fetchone()
    return not row or not row[0] or row[1] is not None or row[2] in {"failed", "superseded"}


def session_reply_part(conn, session):
    if session.get("anchor_part_id") and not panel_retired(conn, session["session_id"]):
        return session["anchor_part_id"]
    row = conn.execute(
        """SELECT part_id FROM outbound_parts WHERE session_id=%s AND generation_job_id=%s
        AND operation='document' AND artifact->>'kind'='pdf' AND state='sent'
        ORDER BY sent_at DESC,part_id LIMIT 1""",
        (session["session_id"], session["current_job_id"]),
    ).fetchone()
    return row[0] if row else session.get("origin_part_id")


def plan_preparation_update(conn, session_id, config, now, *, force_new=False):
    row = session_row(conn, session_id, config, lock=True)
    if row["anchor_part_id"] and not force_new and panel_retired(conn, session_id):
        return row["anchor_part_id"]
    states = {
        "draft": "Choose template and language",
        "queued": "Queued",
        "tailoring": "Tailoring resume",
        "compiling": "Compiling and checking PDF",
        "ready": "Ready for review",
        "waiting_information": "Paused: CV preparation needs attention.",
        "waiting_access": "Waiting for model access or daily budget",
        "failed": "Failed: retry explicitly after reviewing the issue.",
    }
    body = f"{vacancy_title(row['evaluation'])}\nCV: {states.get(row['generation_state'], row['generation_state'])}\nTemplate: {row['template_id'] or 'select one'}; language: {row['language']}\n{row['selection_reason']}\nVacancy v{row['vacancy_version']}; CV revision {row['revision']}\n/prepare {row['short_id']}"
    from .resume_questions import SETUP_ERRORS, FAILURE_ERRORS, unanswered_questions

    questions = (
        unanswered_questions(conn, row)
        if row["generation_state"] in {"waiting_information", "waiting_access", "failed"}
        else []
    )
    if row["generation_state"] == "failed":
        code = (row.get("details") or {}).get("error_code")
        explanation = (
            FAILURE_ERRORS.get(code)
            or SETUP_ERRORS.get(code)
            or (
                "The CV revision could not be completed. Your requested changes are saved. "
                "Retry with saved details or choose Edit requested changes."
            )
        )
        body = body.replace("CV: " + states["failed"], "CV: " + explanation)
        previous = last_successful_job(conn, session_id)
        if previous:
            body += f"\nYour last successful CV (revision {previous[1]}) is available below."
    if row["generation_state"] == "waiting_information":
        explanation = SETUP_ERRORS.get((row.get("details") or {}).get("error_code"))
        if not explanation and questions:
            explanation = "Confirmed facts conflict — press Answer questions to clarify."
        if explanation:
            body = body.replace("CV: " + states["waiting_information"], "CV: " + explanation)
    if row["generation_state"] == "waiting_access":
        from .resume_questions import access_message

        body = body.replace(
            "CV: " + states["waiting_access"],
            "CV: " + access_message(row.get("details") or {}, config.timezone),
        )
    if row["generation_state"] in {"waiting_information", "waiting_access", "failed"}:
        body += "\nRetry with saved details uses the same resume facts and template. Reload CV files reads your updated resume and experience files first."
        if questions:
            body += "\nPlease answer the questions before retrying; a retry alone adds no new information."
    applied = conn.execute(
        "SELECT applied FROM manual_applications WHERE owner_id=%s AND vacancy_id=%s",
        (config.owner_id, row["vacancy_id"]),
    ).fetchone()
    body += "\nApplication: " + (
        "Applied (marked manually)" if applied and applied[0] else "No manual application recorded"
    )
    if row.get("details"):
        if row["details"].get("error_code"):
            if (
                row["details"]["error_code"]
                not in {
                    "writer_daily_budget",
                    "writer_needs_information",
                    "codex_quota",
                    "codex_chatgpt_login_required",
                }
                | SETUP_ERRORS.keys()
                | FAILURE_ERRORS.keys()
            ):
                body += "\nThe request needs attention before generation can continue. Review the issue before retrying."
        for question in questions[:3]:
            body += "\n• " + question
    if row["generation_state"] == "draft":
        body += "\nGenerate PDF sends the pinned vacancy and confirmed experience through your existing model connection. LaTeX layout compiles locally. Review the resulting CV before applying."
    if row["current_job_id"]:
        delivered = conn.execute(
            "SELECT delivered_at FROM preparation_jobs WHERE job_id=%s", (row["current_job_id"],)
        ).fetchone()
        delivery = conn.execute(
            "SELECT state FROM outbound_parts WHERE generation_job_id=%s AND operation='document' AND artifact->>'kind'='pdf' ORDER BY created_at DESC LIMIT 1",
            (row["current_job_id"],),
        ).fetchone()
        if delivered and delivered[0]:
            body += "\nPDF delivered. Application submission is manual."
        elif delivery:
            body += "\nPDF delivery: " + delivery[0] + ". Retrieve PDF reuses this result."
    markup = session_keyboard(conn, row, config, now)
    if row["anchor_part_id"] and not force_new:
        updated = conn.execute(
            "UPDATE outbound_parts SET body=%s,reply_markup=%s WHERE part_id=%s AND state='pending' AND attempt_count=0 RETURNING part_id",
            (body, Jsonb(markup), row["anchor_part_id"]),
        ).fetchone()
        if updated:
            bind_controls(conn, updated[0], markup)
            return updated[0]
        pending = conn.execute(
            "SELECT part_id FROM outbound_parts WHERE session_id=%s AND operation='edit' AND state='pending' AND attempt_count=0 FOR UPDATE",
            (session_id,),
        ).fetchone()
        if pending:
            conn.execute(
                "UPDATE outbound_parts SET body=%s,reply_markup=%s WHERE part_id=%s",
                (body, Jsonb(markup), pending[0]),
            )
            bind_controls(conn, pending[0], markup)
            return pending[0]
        part = queue_text(conn, config, session_id, body, now, role="status", markup=markup)
        conn.execute(
            "UPDATE outbound_parts SET operation='edit',target_part_id=%s WHERE part_id=%s",
            (row["anchor_part_id"], part),
        )
        return part
    part = queue_text(
        conn,
        config,
        session_id,
        body,
        now,
        role="anchor",
        reply_part_id=row["origin_part_id"],
        markup=markup,
    )
    conn.execute(
        "UPDATE preparation_sessions SET anchor_part_id=%s,anchor_message_id=NULL WHERE session_id=%s",
        (part, session_id),
    )
    return part


def request_draft(
    conn,
    session_id,
    config,
    now,
    *,
    instructions="",
    new_revision=False,
    refresh_inputs=False,
    refresh_preferences=False,
    owner_answers=None,
):
    row = session_row(conn, session_id, config, lock=True)
    if row["current_job_id"] and not new_revision:
        raw = conn.execute(
            "SELECT request FROM preparation_jobs WHERE job_id=%s", (row["current_job_id"],)
        ).fetchone()[0]
        return parse_draft_request(raw)
    if new_revision and row["generation_state"] not in {
        "ready",
        "failed",
        "waiting_information",
        "waiting_access",
    }:
        raise ValueError("generation_already_active")
    choices = [
        item
        for item in catalog(conn, config)
        if (item["template_id"], item["version"], item["language"])
        == (row["template_id"], row["template_version"], row["language"])
    ]
    if refresh_inputs:
        compatible = [
            item
            for item in catalog(conn, config)
            if (item["template_id"], item["language"]) == (row["template_id"], row["language"])
            and item["version"] >= row["template_version"]
        ]
        choices = [max(compatible, key=lambda item: item["version"])] if compatible else []
    if len(choices) != 1 and row["current_job_id"] and not refresh_inputs:
        previous = conn.execute(
            "SELECT request FROM preparation_jobs WHERE job_id=%s", (row["current_job_id"],)
        ).fetchone()[0]
        if (previous["template_id"], previous["template_version"], previous["language"]) == (
            row["template_id"],
            row["template_version"],
            row["language"],
        ):
            choices = [previous]
    if len(choices) != 1:
        raise ValueError("choose_supported_template_and_language")
    template_version = choices[0].get("version", row["template_version"])
    context = conn.execute(
        "SELECT payload FROM application_contexts WHERE vacancy_id=%s AND vacancy_version=%s",
        (row["vacancy_id"], row["vacancy_version"]),
    ).fetchone()
    if context is None:
        raise ValueError("vacancy_context_pending")
    if (
        new_revision
        and not instructions
        and row["current_job_id"]
        and row["generation_state"] in {"failed", "waiting_information", "waiting_access"}
    ):
        previous = conn.execute(
            "SELECT request FROM preparation_jobs WHERE job_id=%s", (row["current_job_id"],)
        ).fetchone()[0]
        instructions = previous.get("instructions", "")
    if owner_answers is None:
        previous = (
            conn.execute(
                "SELECT request FROM preparation_jobs WHERE job_id=%s", (row["current_job_id"],)
            ).fetchone()
            if row["current_job_id"]
            else None
        )
        owner_answers = [
            OwnerAnswer.model_validate_json(json.dumps(a))
            for a in (previous[0].get("owner_answers", []) if previous else [])
        ]
    reference = context[0]["content"]
    general = (
        reference.get("origin") != "hirify_api" or "quality" in reference or "source" in reference
    )
    context_model = ApplicationContextV2 if general else ApplicationContext
    request_model = (
        DraftRequestV4
        if general
        else DraftRequestV3
        if refresh_preferences
        else DraftRequestV2
        if owner_answers
        else DraftRequest
    )
    request = request_model(
        owner_id=config.owner_id,
        session_id=session_id,
        job_id=uuid4(),
        revision=row["revision"] + 1,
        context=context_model.model_validate_json(json.dumps(context[0])),
        template_id=row["template_id"],
        template_version=template_version,
        language=row["language"],
        instructions=instructions,
        parent_job_id=row["current_job_id"],
        refresh_inputs=refresh_inputs,
        **({"request_version": 4} if general else {}),
        **({"refresh_preferences": True} if refresh_preferences else {}),
        **({"owner_answers": owner_answers} if owner_answers else {}),
    )
    conn.execute(
        "INSERT INTO preparation_jobs(job_id,session_id,revision,request) VALUES(%s,%s,%s,%s)",
        (request.job_id, session_id, request.revision, Jsonb(request.model_dump(mode="json"))),
    )
    conn.execute(
        "UPDATE preparation_sessions SET current_job_id=%s,revision=%s,template_version=%s,generation_state='queued',state_version=0,result=NULL,disclosure_version=1 WHERE session_id=%s",
        (request.job_id, request.revision, template_version, session_id),
    )
    enqueue_event(
        conn,
        "application.draft.requested",
        (
            EventEnvelopeV4
            if general
            else EventEnvelopeV3
            if refresh_preferences
            else EventEnvelopeV2
            if owner_answers
            else EventEnvelope
        )(
            event_id=uuid4(),
            schema_version=4
            if general
            else 3
            if refresh_preferences
            else 2
            if owner_answers
            else 1,
            occurred_at=now,
            correlation_id=request.job_id,
            payload=request,
        ),
    )
    plan_preparation_update(
        conn, session_id, config, now, force_new=panel_retired(conn, session_id)
    )
    return request
