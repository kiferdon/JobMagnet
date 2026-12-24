"""Pure rendering and conservative template recommendations."""

import json
import re
from .rich_text import split_html_notification, utf16_size
from .rendering import render_live_notification
from .digests import EVALUATION

# The matcher pins a CV context only for a complete vacancy description; a job known
# only from its source post (or a fragment) never gets one without a new retrieval.
_GENERATE_BLOCKED = {
    "vacancy_context_pending": (
        "Cannot generate a CV: the full job description has not been retrieved; only "
        "the source post is available. Retry retrieval, or send /do prepare cv for "
        "<job URL> to fetch the job page directly."
    ),
}


def select_template(catalog, evaluation, language, *, thresholds=None, weights=None):
    from job_watcher.domain.routing import best_result

    best = best_result(
        evaluation.get("profile_results", []), thresholds=thresholds, weights=weights
    )
    if best and best.get("cv_references"):
        # A reference may name a retired per-language template ("cpp-en"); it then means
        # the shared template ("cpp") in any language.
        references = set(best["cv_references"]) | {
            re.sub(r"-(?:en|ru)$", "", reference) for reference in best["cv_references"]
        }
        matches = [
            item
            for item in catalog
            if item["language"] == language and item["template_id"] in references
        ]
        if len(matches) == 1:
            return matches[0], "Suggested by the matching professional profile."
        return None, "Choose a template: no unique profile variant is available in this language."
    title = (
        evaluation.get("facts", {}).get("role") or evaluation.get("facts", {}).get("title") or ""
    ).casefold()
    template_id = (
        "gamedev"
        if re.search(r"game|игр|unreal|unity", title)
        else "hft"
        if re.search(r"hft|high.frequency", title)
        else "cpp"
        if re.search(r"c\+\+", title)
        else None
    )
    # A retired per-language template ("cpp-en") still answers to its shared ID.
    matches = [
        item
        for item in catalog
        if item["language"] == language
        and re.sub(r"-(?:en|ru)$", "", item["template_id"]) == template_id
    ]
    if len(matches) == 1:
        return matches[0], f"Role wording suggests {template_id}; {language} template."
    return None, "Choose a template: the role or available variants are ambiguous."


def template_variant(catalog, target, language):
    """The catalog variant a template button picks, or None when it is gone.

    A button names only the template; the session language picks the variant, and a
    template with a single variant switches the language. Buttons sent before this
    rule named one variant and keep selecting it while it is published.
    """
    variants = [item for item in catalog if item["template_id"] == target.get("template_id")]
    if "language" in target:
        return next(
            (
                item
                for item in variants
                if (item["language"], item["version"]) == (target["language"], target["version"])
            ),
            None,
        )
    return next((item for item in variants if item["language"] == language), None) or (
        variants[0] if len(variants) == 1 else None
    )


def selector_parts(candidates, config, *, manual=False, weights=None):
    budget = config.delivery_limits.max_utf16_units - 64
    header = "📬 <b>Vacancy digest preview</b>" if manual else "📬 <b>Vacancy digest</b>"
    current = header + f"\n{len(candidates)} matching vacancies"
    entries = []
    parts = []
    for ordinal, payload in enumerate(candidates, 1):
        body = f"<b>{ordinal}.</b> " + render_live_notification(
            EVALUATION.validate_json(json.dumps(payload)),
            config.timezone,
            config.match_thresholds,
            weights,
        )
        # Oversized atomic anchors keep readable text and their URL in the snapshot.
        body = re.sub(
            r'<a href="[^"]*">.*?</a>',
            lambda m: (
                m.group()
                if utf16_size(m.group()) <= budget - 32
                else m.group().split(">", 1)[1][:-4]
                + " [Link exceeds the message limit; open via selector or dashboard.]"
            ),
            body,
            flags=re.S,
        )
        chunks = split_html_notification(body, budget - 24)
        for index, chunk in enumerate(chunks):
            if index:
                chunk = "<i>Entry continued</i>\n" + chunk
            if utf16_size(current + "\n\n" + chunk) > budget:
                parts.append((current, entries))
                current = ""
                entries = []
            current += ("\n\n" if current else "") + chunk
            if index == 0:
                entries.append({**payload, "selector_ordinal": ordinal})
    if not candidates:
        current += "\nNo matching vacancies since the previous planned digest."
    if current:
        parts.append((current, entries))
    return parts


def vacancy_title(evaluation):
    facts = evaluation.get("facts", {})
    preview = evaluation.get("preview") or {}
    company = (preview.get("company") or {}).get("value") or facts.get("company")
    role = (preview.get("role") or {}).get("value") or facts.get("role") or facts.get("title")
    return " — ".join(value for value in (company, role or "Vacancy") if value)[:250]


def handle_preparation_update(conn, update, config, now):
    from uuid import UUID
    from .control import binding_matches
    from .preparation_repository import (
        prepare_vacancy,
        session_row,
        catalog,
        plan_preparation_update,
        request_draft,
        queue_text,
    )
    from .interaction_cleanup import interaction_lock, retire_group, retire_panel

    interaction_lock(conn)
    if not binding_matches(conn, config):
        return False
    if update.callback_data:
        if not update.callback_data.startswith("a:") or len(update.callback_data.encode()) > 64:
            return False
        row = conn.execute(
            "SELECT action,session_id,origin_part_id,target,control_part_id FROM action_tokens WHERE token=%s AND owner_id=%s AND destination_chat_id=%s AND notification_bot_id=%s",
            (update.callback_data[2:], config.owner_id, update.chat_id, config.notification_bot_id),
        ).fetchone()
        if row is None:
            return False
        name, session_id, origin, target, control_id = row
        control = None
        if control_id:
            control = conn.execute(
                """SELECT p.preparation_role,COALESCE(p.cleanup_requested_at,t.cleanup_requested_at)
                FROM outbound_parts p LEFT JOIN outbound_parts t ON p.operation='edit' AND t.part_id=p.target_part_id
                WHERE p.part_id=%s AND p.session_id=%s AND p.destination_chat_id=%s AND p.notification_bot_id=%s""",
                (control_id, session_id, config.destination_chat_id, config.notification_bot_id),
            ).fetchone()
            if not control or control[1] is not None:
                return False
        elif session_id and update.message_id:
            legacy = conn.execute(
                "SELECT part_id,reply_markup FROM outbound_parts WHERE session_id=%s AND destination_chat_id=%s AND notification_bot_id=%s AND telegram_message_id=%s AND purpose='preparation' AND preparation_role='notice' AND cleanup_requested_at IS NULL",
                (
                    session_id,
                    config.destination_chat_id,
                    config.notification_bot_id,
                    update.message_id,
                ),
            ).fetchone()
            if (
                legacy
                and name in {"feedback", "feedback_reason", "feedback_note", "feedback_undo"}
                and any(
                    button.get("callback_data") == update.callback_data
                    for buttons in (legacy[1] or {}).get("inline_keyboard", [])
                    for button in buttons
                )
            ):
                control_id = legacy[0]
                control = ("legacy_feedback", None)
                conn.execute(
                    "UPDATE outbound_parts SET preparation_role='legacy_feedback' WHERE part_id=%s",
                    (control_id,),
                )
        accepted = conn.execute(
            "INSERT INTO bot_updates VALUES(%s,'callback',%s) ON CONFLICT DO NOTHING RETURNING update_id",
            (update.update_id, now),
        ).fetchone()
        if not accepted:
            return False
        if name in {"select", "select_feedback", "select_source"}:
            selected = prepare_vacancy(
                conn,
                config,
                UUID(target["vacancy_id"]),
                target["vacancy_version"],
                origin,
                now,
                evaluation=target,
                show_anchor=name == "select",
            )
            if name == "select_feedback":
                from .feedback import prompt_free_feedback

                prompt_free_feedback(conn, session_row(conn, selected, config), config, now)
            elif name == "select_source":
                from .application_links import request_link

                request_link(
                    conn, config, target, origin, now, session=session_row(conn, selected, config)
                )
            return True
        if not session_id:
            return False
        session = session_row(conn, session_id, config, lock=True)
        completed = True
        if name == "dismiss":
            if not control_id:
                return False
            retire_group(conn, control_id, config, now, message_id=update.message_id)
            if control and control[0] == "feedback":
                from .interaction_cleanup import retire_feedback_parent

                retire_feedback_parent(conn, control_id, config, now)
            return True
        if name in {"template", "language"}:
            if session["generation_state"] in {"queued", "tailoring", "compiling"}:
                return True
            if name == "template":
                chosen = template_variant(catalog(conn, config), target, session["language"])
                if chosen is None:
                    return True
                conn.execute(
                    "UPDATE preparation_sessions SET template_id=%s,template_version=%s,language=%s,selection_reason=%s WHERE session_id=%s",
                    (
                        chosen["template_id"],
                        chosen["version"],
                        chosen["language"],
                        "Selected explicitly.",
                        session_id,
                    ),
                )
            else:
                language = target.get("language")
                if language not in {"en", "ru"}:
                    return True
                # The same template in the new language; otherwise the owner picks one.
                chosen = next(
                    (
                        item
                        for item in catalog(conn, config)
                        if item["language"] == language
                        and item["template_id"] == session["template_id"]
                    ),
                    None,
                )
                completed = chosen is not None
                conn.execute(
                    "UPDATE preparation_sessions SET language=%s,template_id=%s,template_version=%s,selection_reason=%s WHERE session_id=%s",
                    (
                        language,
                        chosen["template_id"] if chosen else None,
                        chosen["version"] if chosen else None,
                        "Language selected; choose a compatible template."
                        if not chosen
                        else "Compatible language variant selected.",
                        session_id,
                    ),
                )
            plan_preparation_update(conn, session_id, config, now)
        elif name == "generate":
            try:
                request_draft(conn, session_id, config, now)
            except ValueError as error:
                completed = False
                queue_text(
                    conn,
                    config,
                    session_id,
                    _GENERATE_BLOCKED.get(str(error), "Cannot generate yet: " + str(error) + "."),
                    now,
                    reply_part_id=session["anchor_part_id"],
                )
        elif name == "latest":
            prepare_vacancy(
                conn,
                config,
                session["vacancy_id"],
                target["version"],
                session["origin_part_id"],
                now,
            )
            if control and control[0] == "anchor":
                retire_panel(conn, session_id, config, now)
        else:
            from .preparation_actions import handle_session_action

            completed = handle_session_action(conn, name, target, session, config, now)
        if (
            completed
            and control_id
            and control[0] in {"settings", "legacy_feedback", "feedback_menu", "confirmation"}
        ):
            retire_group(conn, control_id, config, now, message_id=update.message_id)
        if (
            completed
            and name in {"applied", "undo_applied"}
            and control
            and control[0] == "anchor"
            and session["generation_state"] in {"draft", "ready", "failed"}
        ):
            retire_panel(conn, session_id, config, now)
        if completed and name == "withdraw_feedback" and control_id:
            retire_group(conn, control_id, config, now, message_id=update.message_id)
        return True
    if update.text and update.text.startswith("/prepare "):
        short = update.text.split(maxsplit=1)[1].strip()
        row = conn.execute(
            "SELECT session_id FROM preparation_sessions WHERE short_id=%s AND owner_id=%s AND destination_chat_id=%s AND notification_bot_id=%s",
            (short, config.owner_id, config.destination_chat_id, config.notification_bot_id),
        ).fetchone()
        if not row:
            return False
        accepted = conn.execute(
            "INSERT INTO bot_updates VALUES(%s,'prepare',%s) ON CONFLICT DO NOTHING RETURNING update_id",
            (update.update_id, now),
        ).fetchone()
        if not accepted:
            return False
        plan_preparation_update(conn, row[0], config, now, force_new=True)
        return True
    if update.reply_to_message_id and update.text:
        from .preparation_actions import handle_prompt_reply

        return handle_prompt_reply(conn, update, config, now)
    return False
