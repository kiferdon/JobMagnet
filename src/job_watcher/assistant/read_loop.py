"""Bounded read rounds: the model asks for read-only queries, sees rows, then answers."""

import copy
import json

from job_watcher.contracts.assistant import AnswerAction, AssistantPlan

# Measured as ASCII-escaped JSON, the form that crosses the service CLI and is
# counted by MAX_OBSERVATION_BYTES; six rounds stay under that limit.
MAX_ROUND_CHARACTERS = 120000

# Actions that change owner state immediately, without a confirmation button.
IMMEDIATE_MUTATIONS = {"change_preference", "revise_cv", "prepare_custom_job"}


def run_reads(plan, bridge):
    """Execute every read of a plan; failures become observations, not exceptions."""
    reads = []
    for action in plan.actions:
        if action.kind != "read_data":
            continue
        try:
            result = bridge.invoke(action.service, "read_data", {"sql": action.sql})
        except (RuntimeError, ValueError):
            result = {"error_code": "read_unavailable", "error": "The service did not answer."}
        reads.append(
            {
                "key": action.key,
                "service": action.service,
                "purpose": action.purpose,
                "sql": action.sql,
                "result": result,
            }
        )
    return _bounded(reads)


def _bounded(reads):
    """Trim rows from the largest results until the round fits its size limit."""
    while len(json.dumps(reads)) > MAX_ROUND_CHARACTERS:
        largest = max(
            (r for r in reads if r["result"].get("rows")),
            key=lambda r: len(json.dumps(r["result"]["rows"])),
            default=None,
        )
        if largest is None:
            break
        rows = largest["result"]["rows"]
        largest["result"]["rows"] = rows[: len(rows) // 2]
        largest["result"]["row_count"] = len(largest["result"]["rows"])
        largest["result"]["truncated"] = True
    return reads


def round_context(context, observations, settings, text, *, final):
    """The saved context plus read results, trimmed to the model input limit."""
    value = dict(context)
    value["read_rounds"] = {
        "used": len(observations),
        "max": settings.max_read_rounds,
        "more_reads_allowed": not final,
        "rule": (
            "Answer now from the observations; no more reads will run."
            if final
            else "Set needs_results with only read_data actions to read more, or return the final plan."
        ),
    }
    value["observations"] = [
        {"round": o["round"], "reads": copy.deepcopy(o["reads"])} for o in observations
    ]
    ceiling = settings.max_input_characters - len(text) - 2000

    def size():
        return len(json.dumps(value, ensure_ascii=False))

    while size() > ceiling:
        results = [
            read["result"]
            for item in value["observations"]
            for read in item["reads"]
            if read["result"].get("rows")
        ]
        if results:
            target = results[0]  # Oldest rows go first; the newest answer the latest question.
            target["rows"] = target["rows"][: len(target["rows"]) // 2]
            target["row_count"] = len(target["rows"])
            target["truncated"] = True
            target["trimmed_for_model_input"] = True
            continue
        if value.get("references"):
            value["references"] = {}
            continue
        history = value.get("conversation", {}).get("history")
        if history:
            value["conversation"] = {**value["conversation"], "history": history[1:]}
            continue
        raise ValueError("assistant read context exceeds input limit")
    return value


def limit_plan():
    return AssistantPlan(
        actions=[
            AnswerAction(
                kind="answer",
                key="read_limit",
                text="I reached the read limit for one request before I could answer. Please narrow the question or ask a follow-up.",
            )
        ]
    )


def interpret_with_reads(claim, context, bridge, interpret, checkpoint):
    """Run model rounds until a final plan; return it with all observations and usage."""
    settings = claim.settings
    observations = list(claim.observations)
    usage = {}
    while True:
        final = (
            not settings.read_enabled
            or not context.get("read")
            or len(observations) >= settings.max_read_rounds
        )
        plan, used = interpret(
            round_context(context, observations, settings, claim.text, final=final)
        )
        for key, number in (used or {}).items():
            if type(number) is int:
                usage[key] = usage.get(key, 0) + number
        if not plan.needs_results:
            return plan, observations, usage
        if final:
            return limit_plan(), observations, usage
        observation = {"round": len(observations), "reads": run_reads(plan, bridge)}
        checkpoint(observation)
        observations.append(observation)


def saved_reads(observations, outcomes):
    """Read results by action key; later rounds and final-plan reads win."""
    reads = {}
    for item in observations:
        for read in item["reads"]:
            reads[read["key"]] = read
    for key, outcome in outcomes.items():
        if isinstance(outcome, dict) and isinstance(outcome.get("read"), dict):
            reads[key] = outcome["read"]
    return reads


def read_summary(action, read):
    """Reply text for a final-plan read that no show_results action displays."""
    result = read["result"]
    count = result.get("row_count", len(result.get("rows", [])))
    text = f"{action.purpose}: {count} row{'s' if count != 1 else ''}"
    rows = result.get("rows") or []
    if len(rows) == 1 and len(rows[0]) == 1:
        text += f" — {rows[0][0]}"
    elif result.get("truncated"):
        text += " (cut to the row limit)"
    return text + "."


def confirmation_outcome(action):
    data = action.model_dump(mode="json", exclude={"key"})
    summary = json.dumps(data, ensure_ascii=False)
    if len(summary) > 600:
        summary = summary[:600] + "…"
    return {
        "state": "needs_clarification",
        "text": "I read project data while handling this request, so I did not apply this change automatically: "
        + summary,
    }
