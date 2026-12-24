"""Whitelisted service-owned read interfaces for conversational project questions."""

from datetime import UTC
import json

from job_watcher.contracts.assistant import QueryMatchesAction


def _snapshot(conn, settings, now):
    config = settings.config
    service = settings.service
    value = {
        "service": service,
        "checked_at": now.astimezone(UTC).isoformat(),
        "loaded_mode": config.mode,
    }
    if service == "matcher":
        value["search_policy"] = next(
            (
                r.operand.model_dump(mode="json")
                for p in config.profiles
                for r in p.required
                if r.field == "work_options"
            ),
            None,
        )
        value.update(
            model=config.codex.model,
            reasoning=config.codex.reasoning,
            profiles=[
                {
                    "id": p.id,
                    "name": p.name,
                    "version": p.version,
                    "professional_focus": p.professional_focus,
                }
                for p in config.profiles
                if p.enabled
            ],
        )
    elif service == "application_writer":
        value.update(
            model=config.writer.model,
            reasoning=config.writer.reasoning,
            validation_model=config.writer.validation_model,
            validation_reasoning=config.writer.validation_reasoning,
        )
    elif service == "telegram_bot":
        value.update(
            assistant={
                "model": config.assistant.model,
                "reasoning": config.assistant.reasoning,
                "enabled": config.assistant.enabled,
            },
            rule="Only authenticated owner requests may authorize operations.",
            timezone=config.timezone,
        )
        value["preferences"] = [
            {"action_id": str(ident), "scope": scope, "preference": payload, "state": state}
            for ident, scope, payload, state in conn.execute(
                "SELECT action_id,scope_key,payload,state FROM assistant_preferences WHERE owner_id=%s AND desired_active ORDER BY created_at DESC LIMIT 100",
                (config.owner_id,),
            ).fetchall()
        ]
    elif service == "telegram_reader":
        value["sources"] = [
            s.model_dump(include={"id", "address", "enabled", "collection_reviewed"})
            for s in config.sources
        ]
        value["reader_enabled"] = config.reader_enabled
    elif service == "web_reader":
        value["hirify_enabled"] = config.hirify_enabled
    from job_watcher.infrastructure.runtime_control import loaded_evidence

    value.update(loaded_evidence(service))
    if service == "telegram_reader" and config.reader_enabled and value.get("runtime_health"):
        states = {
            ident: (initialized, error)
            for ident, initialized, error in conn.execute(
                "SELECT source_id,initialized,last_error_code FROM telegram_source_state"
            ).fetchall()
        }
        sources_ready = all(
            s.id in states and states[s.id][0] and states[s.id][1] is None
            for s in config.sources
            if s.enabled
        )
        value["runtime_health"]["healthy"] = value["runtime_health"]["healthy"] and sources_ready
    return value


def _service_query(conn, settings, incoming, now):
    from job_watcher.config_live import LiveConfig

    if not isinstance(settings.config, LiveConfig):
        raise ValueError("project queries require live configuration")
    if set(incoming) - {"operation", "arguments"}:
        raise ValueError("unknown project query field")
    operation = incoming.get("operation")
    arguments = incoming.get("arguments") or {}
    config = settings.config
    if settings.service == "matcher" and operation == "source_statistics":
        from job_watcher.matcher.source_statistics import source_statistics

        if set(arguments) - {"days", "minimum_sample"}:
            raise ValueError("unsupported source statistics argument")
        return source_statistics(conn, config, now, **arguments)
    if settings.service == "telegram_reader" and operation == "inspect_source":
        from job_watcher.telegram_reader.inspections import request_inspection

        return request_inspection(conn, arguments["address"], now)
    if operation == "configuration_versions":
        if settings.service == "matcher":
            ids = arguments.get("profile_ids", [])
            if (
                not isinstance(ids, list)
                or len(ids) > 1000
                or any(not isinstance(v, str) for v in ids)
            ):
                raise ValueError("Invalid profile version query")
            profiles = dict(
                conn.execute(
                    "SELECT profile_id,max(profile_version) FROM profile_versions WHERE profile_id=ANY(%s) GROUP BY profile_id",
                    (ids,),
                ).fetchall()
            )
            policy = conn.execute(
                "SELECT COALESCE(max((profile->>'policy_version')::integer),0) FROM profile_versions"
            ).fetchone()[0]
            return {"profiles": profiles, "policy_version": policy}
        if settings.service == "telegram_bot":
            row = conn.execute(
                "SELECT schedule_version FROM digest_schedule_state WHERE singleton"
            ).fetchone()
            return {"digest_version": row[0] if row else 0}
        raise ValueError("Unsupported configuration version query")
    if operation == "activation_health":
        from job_watcher.infrastructure.runtime import check_health
        from job_watcher.infrastructure.runtime_control import loaded_evidence

        check_health(settings)
        return {
            "healthy": loaded_evidence(settings.service).get("runtime_health", {}).get("healthy")
            is True
        }
    if operation == "backup_state":
        from .backup import export_owned_state

        return export_owned_state(conn, settings.service)
    if operation == "set_drain":
        from job_watcher.infrastructure.runtime_control import set_drain

        return set_drain(conn, arguments, now)
    if operation == "drain_status":
        from job_watcher.infrastructure.runtime_control import drain_status

        return drain_status(conn, settings.service)
    if operation == "snapshot":
        return _snapshot(conn, settings, now)
    if settings.service == "application_writer" and operation == "template_capabilities":
        from uuid import UUID
        from job_watcher.application_writer.templates import TemplateSnapshot

        if arguments.get("owner_id") != config.owner_id:
            raise ValueError("Wrong template owner")
        row = conn.execute(
            "SELECT input_snapshot FROM draft_jobs WHERE job_id=%s AND owner_id=%s",
            (UUID(arguments["job_id"]), config.owner_id),
        ).fetchone()
        if not row or not row[0]:
            return {"unavailable": True}
        template = TemplateSnapshot.model_validate_json(json.dumps(row[0]["template"]))
        return {
            "template_id": template.metadata.template_id,
            "version": template.metadata.version,
            "editable_bindings": [
                {"id": b.id, "text": b.original_text[:1200]} for b in template.bindings[:20]
            ],
            "rule": "Only listed bindings are editable by CV generation; fixed content needs a template proposal.",
        }
    if settings.service == "matcher" and operation == "query_matches":
        from job_watcher.matcher.feed import list_feed

        action = QueryMatchesAction.model_validate_json(json.dumps(arguments))
        if action.profile and action.profile not in {p.id for p in config.profiles if p.enabled}:
            raise ValueError("unknown match profile")
        page = list_feed(
            conn,
            config=config,
            limit=action.limit,
            sort=action.sort,
            q=action.query,
            profile=action.profile,
            min_score=action.min_score,
            category="matched",
        )
        items = []
        for item in page["items"]:
            url = conn.execute(
                "SELECT payload->>'application_url' FROM live_evaluations WHERE vacancy_id=%s AND vacancy_version=%s",
                (item["id"], item["version"]),
            ).fetchone()
            items.append(
                {
                    "id": item["id"],
                    "version": item["version"],
                    "url": url[0] if url else "",
                    "title": item.get("role") or item["preview"],
                    "score": item["score"],
                    "received_at": item["received_at"],
                }
            )
        return {
            "items": items,
            "filter": ("Text filter: " + action.query)
            if action.query
            else "Profile: " + action.profile
            if action.profile
            else "All matching profiles",
            "snapshot": page["snapshot"],
        }
    if settings.service == "telegram_bot":
        if operation == "source_review_prerequisite":
            from job_watcher.telegram_bot.assistant_sources import source_review_prerequisite

            return source_review_prerequisite(conn, config, arguments, now)
        if operation == "source_review_proof":
            from job_watcher.telegram_bot.assistant_sources import source_review_proof

            return source_review_proof(conn, config, arguments, now)
        if operation == "template_proposal":
            return _template_proposal(conn, config, arguments, now)
        if operation == "register_proposal":
            from job_watcher.telegram_bot.assistant_proposals import register_proposal

            return register_proposal(conn, config, arguments, now)
        if operation == "apply_action":
            return _apply_action(conn, config, arguments, now)
        if operation == "show_results":
            from job_watcher.telegram_bot.assistant_results import show_results

            return show_results(conn, config, arguments, now)
        if operation == "conversation":
            return _conversation(conn, config, arguments, now)
        if operation == "tasks":
            rows = conn.execute(
                "SELECT task_id,state FROM assistant_tasks WHERE owner_id=%s ORDER BY created_at DESC LIMIT 10",
                (config.owner_id,),
            ).fetchall()
            operations = conn.execute(
                "SELECT operation_id,proposal_id,state FROM assistant_operations WHERE owner_id=%s ORDER BY created_at DESC LIMIT 10",
                (config.owner_id,),
            ).fetchall()
            return {
                "state": "applied",
                "text": "Recent requests:\n"
                + ("\n".join(f"{ident}: {state}" for ident, state in rows) or "None.")
                + "\nConfiguration operations:\n"
                + (
                    "\n".join(
                        f"{ident} (proposal {proposal}): {state}"
                        for ident, proposal, state in operations
                    )
                    or "None."
                ),
                "operations": [
                    {"operation_id": str(ident), "proposal_id": str(proposal), "state": state}
                    for ident, proposal, state in operations
                ],
            }
        if operation == "preferences":
            rows = conn.execute(
                "SELECT action_id,scope_key,payload,state FROM assistant_preferences WHERE owner_id=%s AND desired_active ORDER BY created_at",
                (config.owner_id,),
            ).fetchall()
            return {
                "state": "applied",
                "text": "Saved preferences:\n"
                + (
                    "\n".join(
                        f"{ident} ({scope}, {state}): {payload['text']}"
                        for ident, scope, payload, state in rows
                    )
                    or "None."
                ),
                "rules": [
                    {"action_id": str(ident), "scope": scope, "preference": payload, "state": state}
                    for ident, scope, payload, state in rows
                ],
            }
    raise ValueError("unsupported owning-service project query")


def _apply_action(conn, config, arguments, now):
    from job_watcher.telegram_bot.assistant_repository import (
        AssistantTaskClaim,
        _lease,
        save_assistant_action,
    )
    from job_watcher.contracts.assistant import AssistantPlan
    from .actions import action_id

    claim = AssistantTaskClaim.model_validate_json(json.dumps(arguments["claim"]))
    if claim.owner_id != config.owner_id:
        raise ValueError("wrong owner action")
    _lease(conn, claim, now)
    saved = conn.execute(
        "SELECT plan FROM assistant_tasks WHERE task_id=%s", (claim.task_id,)
    ).fetchone()[0]
    plan = AssistantPlan.model_validate_json(json.dumps(saved))
    matches = [action for action in plan.actions if action.key == arguments["action"]["key"]]
    if len(matches) != 1 or matches[0].model_dump(mode="json") != arguments["action"]:
        raise ValueError("action differs from saved owner interpretation")
    action = matches[0]
    ident = action_id(claim, action.key)
    if str(ident) != arguments["action_id"]:
        raise ValueError("action identity mismatch")
    previous = conn.execute(
        "SELECT outcome FROM assistant_actions WHERE task_id=%s AND action_key=%s",
        (claim.task_id, action.key),
    ).fetchone()
    if previous and previous[0] is not None:
        return previous[0]
    if action.kind == "change_preference":
        from job_watcher.telegram_bot.owner_preferences import request_preference

        outcome = request_preference(conn, claim, action, ident, config, now)
    elif action.kind == "revise_cv":
        from job_watcher.telegram_bot.assistant_cv import request_assistant_revision

        outcome = request_assistant_revision(conn, claim, action, config, now)
    elif action.kind == "prepare_custom_job":
        from job_watcher.telegram_bot.custom_jobs import request_custom_job

        outcome = request_custom_job(conn, claim, action, ident, config, now)
    elif action.kind == "send_job_card":
        from job_watcher.telegram_bot.assistant_cards import queue_assistant_job_card

        outcome = queue_assistant_job_card(conn, claim, action, config, now)
    else:
        raise ValueError("unsupported immediate owner action")
    save_assistant_action(conn, claim, action.key, outcome, now)
    return outcome


def _conversation(conn, config, arguments, now):
    from job_watcher.telegram_bot.assistant_repository import AssistantTaskClaim, _lease

    claim = AssistantTaskClaim.model_validate_json(json.dumps(arguments["claim"]))
    if claim.owner_id != config.owner_id:
        raise ValueError("wrong owner conversation")
    _lease(conn, claim, now)
    history = conn.execute(
        """SELECT r.update_id,r.text_body,t.result,t.question,t.task_id FROM assistant_receipts r
        JOIN assistant_tasks t USING(update_id) WHERE r.owner_id=%s AND r.update_id<%s
        ORDER BY r.update_id DESC LIMIT %s""",
        (config.owner_id, claim.update_id, claim.settings.history_turns),
    ).fetchall()
    anchor = None
    if claim.reply_to_message_id:
        row = conn.execute(
            """SELECT COALESCE(p.session_id,t.session_id),
            COALESCE(p.generation_job_id,t.generation_job_id),
            COALESCE(p.assistant_task_id,t.assistant_task_id),
            COALESCE(p.entry_map,t.entry_map,CASE WHEN d.payload IS NOT NULL THEN jsonb_build_array(d.payload)
                WHEN s.evaluation IS NOT NULL THEN jsonb_build_array(s.evaluation) END),
            s.current_job_id,s.revision,s.template_id
            FROM outbound_parts p LEFT JOIN outbound_parts t ON t.part_id=p.target_part_id
                AND t.destination_chat_id=p.destination_chat_id AND t.notification_bot_id=p.notification_bot_id
            LEFT JOIN preparation_sessions s ON s.session_id=COALESCE(p.session_id,t.session_id)
            LEFT JOIN live_delivery_snapshots d ON d.snapshot_id=COALESCE(p.snapshot_id,t.snapshot_id)
            WHERE p.telegram_message_id=%s AND p.destination_chat_id=%s AND p.notification_bot_id=%s
            ORDER BY p.created_at DESC LIMIT 1""",
            (claim.reply_to_message_id, config.destination_chat_id, config.notification_bot_id),
        ).fetchone()
        if row:
            anchor = {
                "session_id": str(row[0]) if row[0] else None,
                "job_id": str(row[1] or row[4]) if row[1] or row[4] else None,
                "assistant_task_id": str(row[2]) if row[2] else None,
                "entries": row[3],
                "current_job_id": str(row[4]) if row[4] else None,
                "revision": row[5],
                "template_id": row[6],
            }
            if row[1]:
                request = conn.execute(
                    "SELECT request FROM preparation_jobs WHERE job_id=%s", (row[1],)
                ).fetchone()
                if request:
                    anchor["revision"] = request[0]["revision"]
    parent = None
    if claim.parent_task_id:
        linked = conn.execute(
            "SELECT r.text_body,t.question,t.result FROM assistant_tasks t JOIN assistant_receipts r USING(update_id) WHERE t.task_id=%s AND t.owner_id=%s",
            (claim.parent_task_id, config.owner_id),
        ).fetchone()
        if linked:
            parent = {
                "owner_message": linked[0][:10000],
                "question": linked[1],
                "result": (linked[2] or {}).get("text", "")[:10000],
                "vacancy_refs": _vacancy_refs(linked[2]),
            }
    return {
        "reply_anchor": anchor,
        "linked_parent": parent,
        "parent_task_id": str(claim.parent_task_id) if claim.parent_task_id else None,
        "history": [
            {
                "update_id": u,
                "owner_message": text[:6000],
                "result": (result or {}).get("text", "")[:6000],
                "vacancy_refs": _vacancy_refs(result),
                "question": q,
                "task_id": str(t),
            }
            for u, text, result, q, t in reversed(history)
        ],
    }


def _vacancy_refs(result):
    refs = []
    for outcome in (result or {}).get("actions", {}).values():
        for ref in outcome.get("vacancy_refs", []):
            if ref not in refs:
                refs.append(ref)
            if len(refs) == 20:
                return refs
    return refs


def service_query(conn, settings, incoming, now):
    try:
        with conn.transaction():
            return _service_query(conn, settings, incoming, now)
    except ValueError as error:
        # These validation failures are durable per-action outcomes, not transport failures.
        # Suppress Pydantic input reprs and private paths from the owner-visible response.
        from pydantic import ValidationError

        message = (
            "The requested action failed configuration or target validation; no change was committed."
            if isinstance(error, ValidationError)
            else str(error)[:1000]
        )
        return {"action_error": message}


def _template_proposal(conn, config, arguments, now):
    from job_watcher.telegram_bot.assistant_repository import (
        AssistantTaskClaim,
        _lease,
        save_assistant_action,
    )
    from job_watcher.contracts.assistant import AssistantPlan

    claim = AssistantTaskClaim.model_validate_json(json.dumps(arguments["claim"]))
    _lease(conn, claim, now)
    plan = AssistantPlan.model_validate_json(
        json.dumps(
            conn.execute(
                "SELECT plan FROM assistant_tasks WHERE task_id=%s", (claim.task_id,)
            ).fetchone()[0]
        )
    )
    action = next(
        (
            a
            for a in plan.actions
            if a.key == arguments["action"]["key"] and a.kind == "propose_template_edit"
        ),
        None,
    )
    if (
        claim.owner_id != config.owner_id
        or action is None
        or action.model_dump(mode="json") != arguments["action"]
    ):
        raise ValueError("Template proposal differs from accepted owner action")
    from job_watcher.telegram_bot.preparation_repository import session_row

    session = session_row(conn, action.session_id, config)
    if not session or session["current_job_id"] != action.job_id:
        raise ValueError(
            "The template proposal references an outdated CV. Identify the current revision first."
        )
    result = {
        "state": "applied",
        "text": "Template change proposal saved: "
        + action.instructions
        + "\nThis edits fixed template content and requires a coding session plus compiler validation. No CV revision or template deployment was performed.",
        "template_proposal": action.model_dump(mode="json"),
        "deployable": False,
    }
    save_assistant_action(conn, claim, action.key, result, now)
    return result
