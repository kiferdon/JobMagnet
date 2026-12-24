"""Execute validated owner actions through owning services and report actual outcomes."""

from uuid import uuid5, NAMESPACE_URL


def action_id(claim, key):
    return uuid5(NAMESPACE_URL, f"assistant:{claim.owner_id}:{claim.task_id}:{key}")


def _runtime_answer(claim, topic, context):
    runtime = context.get("runtime", {})
    if topic == "models":
        matcher = runtime.get("matcher", {})
        writer = runtime.get("application_writer", {})

        def described(label, snapshot, prefix=""):
            loaded = snapshot.get("loaded_models", {})
            return f"{label} configured: {snapshot.get(prefix + 'model', 'unavailable')} / {snapshot.get(prefix + 'reasoning', 'unavailable')}; service loaded: {loaded.get(prefix + 'model', 'unverified')} / {loaded.get(prefix + 'reasoning', 'unverified')}."

        return (
            f"This turn requested {claim.settings.model} with {claim.settings.reasoning} reasoning. The provider's underlying served model identity is not available.\n"
            + described("Matching", matcher)
            + "\n"
            + described("CV writing", writer)
            + "\n"
            + described("CV validation", writer, "validation_")
        )
    if topic == "profiles":
        entries = runtime.get("matcher", {}).get("profiles", [])
        return "Search profiles:\n" + (
            "\n".join(f"{item['name']} ({item['id']}, v{item['version']})" for item in entries)
            or "No profiles available."
        )
    if topic == "sources":
        entries = runtime.get("telegram_reader", {}).get("sources", [])
        return "Sources:\n" + (
            "\n".join(
                f"{item['address']}: {'enabled' if item['enabled'] else 'disabled'}"
                for item in entries
            )
            or "No Telegram sources available."
        )
    if topic == "status":
        return "\n".join(
            f"{service}: {'unavailable' if data.get('unavailable') else 'available'}"
            for service, data in runtime.items()
        )
    return None


def _execute(root, claim, action, bridge, context, reads=None):
    if action.kind in {"read_data", "show_results"} and (
        not claim.settings.read_enabled or not context.get("read")
    ):
        return {"state": "failed", "text": "Reading project data is turned off or unavailable."}
    if action.kind == "read_data":
        from .read_loop import run_reads

        read = run_reads(type("Plan", (), {"actions": [action]}), bridge)[0]
        result = read["result"]
        return {
            "state": "applied" if "error_code" not in result else "failed",
            "text": ""
            if "error_code" not in result
            else f"Read failed ({result['error_code']}): {result.get('error', '')}",
            "read": read,
        }
    if action.kind == "show_results":
        read = (reads or {}).get(action.read_key)
        if read is None:
            raise ValueError("No saved read result named " + action.read_key)
        result = read["result"]
        if "error_code" in result:
            return {
                "state": "failed",
                "text": f"The read for {action.title} failed ({result['error_code']}): {result.get('error', '')}",
            }
        return bridge.invoke(
            "telegram_bot",
            "show_results",
            {
                # Rows travel once; the service needs only the claim identity.
                "claim": claim.model_dump(
                    mode="json", exclude={"context", "plan", "outcomes", "observations"}
                ),
                "action": action.model_dump(mode="json"),
                "columns": result.get("columns", []),
                "rows": result.get("rows", []),
                "truncated": bool(result.get("truncated")),
            },
        )
    if action.kind == "answer":
        if set(action.evidence_refs) - set(context.get("references", {})):
            raise ValueError("Unknown project evidence reference")
        return {
            "state": "applied",
            "text": action.text + ("".join("\nSource: " + ref for ref in action.evidence_refs)),
        }
    if action.kind == "runtime_status":
        text = _runtime_answer(claim, action.topic, context)
        if text is not None:
            return {"state": "applied", "text": text}
        return bridge.invoke("telegram_bot", action.topic, {"task_id": str(claim.task_id)})
    if action.kind == "query_matches":
        profiles = context.get("runtime", {}).get("matcher", {}).get("profiles", [])
        if action.profile and action.profile not in {p["id"] for p in profiles}:
            raise ValueError("Unknown profile: " + action.profile)
        data = bridge.invoke("matcher", "query_matches", action.model_dump(mode="json"))
        items = data["items"]
        text = f"{len(items)} matches. {data.get('filter', '')}\n" + "\n\n".join(
            f"{index}. {item['title']}\nScore: {item.get('score') or 'unavailable'}; received: {item.get('received_at', 'unavailable')}\n{item['url']}"
            for index, item in enumerate(items, 1)
        )
        return {
            "state": "applied",
            "text": text,
            "vacancy_ids": [item["id"] for item in items],
            "vacancy_refs": [
                {
                    "vacancy_id": item["id"],
                    "vacancy_version": item.get("version"),
                    "url": item.get("url"),
                    "title": item["title"],
                }
                for item in items
            ],
        }
    if action.kind == "record_task_brief":
        return {
            "state": "applied",
            "text": f"Saved task brief: {action.title}\n{action.description}\nThis capability needs a coding session; no code was implemented or deployed.",
            "brief": action.model_dump(mode="json"),
        }
    if action.kind == "propose_template_edit":
        return bridge.invoke(
            "telegram_bot",
            "template_proposal",
            {"claim": claim.model_dump(mode="json"), "action": action.model_dump(mode="json")},
        )
    if action.kind in {"change_preference", "revise_cv", "send_job_card", "prepare_custom_job"}:
        return bridge.invoke(
            "telegram_bot",
            "apply_action",
            {
                "claim": claim.model_dump(mode="json"),
                "action": action.model_dump(mode="json"),
                "action_id": str(action_id(claim, action.key)),
            },
        )
    from .proposals import prepare_project_change

    try:
        manifest, diff = prepare_project_change(root, claim, action, bridge)
    except ValueError:
        if (
            action.kind == "propose_source"
            and action.enabled
            and action.review_confirmation_id is None
        ):
            return bridge.invoke(
                "telegram_bot",
                "source_review_prerequisite",
                {"claim": claim.model_dump(mode="json"), "action": action.model_dump(mode="json")},
            )
        raise
    return bridge.invoke(
        "telegram_bot",
        "register_proposal",
        {
            "claim": claim.model_dump(mode="json"),
            "key": action.key,
            "manifest": manifest.model_dump(mode="json"),
            "diff": diff,
        },
    )


def execute_assistant_plan(
    root, claim, plan, bridge, *, context=None, checkpoint=None, observations=()
):
    from .read_loop import IMMEDIATE_MUTATIONS, confirmation_outcome, read_summary, saved_reads

    context = context if context is not None else claim.context or {}
    outcomes = dict(claim.outcomes)
    # Rows may carry injected vacancy text, so a task that read data asks before
    # applying immediate changes.
    after_reads = bool(observations) or any(a.kind == "read_data" for a in plan.actions)
    ordered = sorted(
        plan.actions,
        key=lambda a: (
            0
            if a.kind == "change_preference" and a.domain == "cv"
            else 1
            if a.kind == "read_data"
            else 2
        ),
    )
    shown = {a.read_key for a in plan.actions if a.kind == "show_results"}
    for action in ordered:
        if action.key in outcomes:
            continue
        try:
            if after_reads and action.kind in IMMEDIATE_MUTATIONS:
                outcome = confirmation_outcome(action)
            else:
                reads = saved_reads(observations, outcomes)
                outcome = _execute(root, claim, action, bridge, context, reads)
        except ValueError as error:
            # Validation errors describe only typed project operands, not subprocess stderr.
            outcome = {"state": "failed", "text": str(error)[:1000]}
        if (
            action.kind == "read_data"
            and action.key not in shown
            and not outcome.get("text")
            and isinstance(outcome.get("read"), dict)
        ):
            outcome = {**outcome, "text": read_summary(action, outcome["read"])}
        outcomes[action.key] = outcome
        if checkpoint:
            checkpoint(action.key, outcome)
    question = plan.question
    downgraded = after_reads and any(a.kind in IMMEDIATE_MUTATIONS for a in plan.actions)
    if downgraded and question is None:
        question = "Should I apply this change? Reply yes to confirm."
    return summarize_outcomes(outcomes, question)


def summarize_outcomes(outcomes, question=None):
    failed = any(item.get("state") in {"failed", "cancelled"} for item in outcomes.values())
    pending = any(item.get("state") == "pending" for item in outcomes.values())
    proposals = any(item.get("state") == "ready_to_deploy" for item in outcomes.values())
    text = "\n\n".join(item.get("text", "") for item in outcomes.values() if item.get("text"))
    if question:
        text += "\n\n" + question
    clarification = any(item.get("state") == "needs_clarification" for item in outcomes.values())
    result = {
        "state": "needs_clarification"
        if question or clarification
        else "partially_failed"
        if failed
        else "ready_to_deploy"
        if proposals
        else "applying"
        if pending
        else "applied",
        "text": text.strip(),
        "question": question,
        "actions": outcomes,
    }
    buttons = [
        row
        for item in outcomes.values()
        for row in item.get("reply_markup", {}).get("inline_keyboard", [])
    ]
    if buttons:
        result["reply_markup"] = {"inline_keyboard": buttons}
    return result
