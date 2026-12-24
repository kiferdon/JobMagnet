"""Reply-bound CV answers and readable budget/access explanations."""

from datetime import datetime, UTC, timedelta
import json
from uuid import uuid4
from zoneinfo import ZoneInfo
from psycopg.types.json import Jsonb
from job_watcher.contracts.applications import OwnerAnswer
from .interaction_cleanup import retire_part


SETUP_ERRORS = {
    "resume_template_needs_baseline": (
        "Paused: the selected CV template needs validation with the installed PDF compiler. "
        "No CV answers are needed. Retry after template validation."
    ),
    "resume_inputs_need_review": (
        "Paused: the local CV template or confirmed experience files need review. "
        "Check those files, then reload CV files and retry."
    ),
    "writer_input_too_large": (
        "Paused: the CV input exceeds the configured size limit. "
        "Reduce the input or adjust the limit, then retry."
    ),
}


FAILURE_ERRORS = {
    "writer_validation_failed": (
        "Independent CV review still found problems after automatic corrections. "
        "No PDF was sent. Your requested changes and the last successful PDF are saved. "
        "Edit the requested changes or reload corrected CV facts and retry."
    ),
    "resume_page_limit": (
        "The revised CV exceeds this template's page limit, even after automatic shortening. "
        "Your requested changes are saved. Choose Edit requested changes to prioritize sections "
        "and shorten lower-relevance material, or choose another template."
    ),
    "resume_layout_overflow": (
        "Some revised content does not fit the template's text area, even after automatic shortening. "
        "Your requested changes are saved. Choose Edit requested changes to shorten that content."
    ),
    "writer_invalid_result": (
        "The writer returned a draft that did not pass content validation. "
        "Your requested changes are saved. Retry with saved details, or edit the requested changes."
    ),
    "codex_timeout": (
        "The model did not finish the revision in time. Your requested changes are saved. "
        "Retry with saved details."
    ),
    "resume_compile_failed": (
        "The PDF could not be compiled from the revised content. Your requested changes are saved. "
        "Retry with saved details, or retrieve the last successful PDF."
    ),
}


def unanswered_questions(conn, session):
    details = session.get("details") or {}
    if details.get("error_code") in SETUP_ERRORS:
        return []
    current = details.get("questions") or []
    if current:
        return current
    row = (
        conn.execute(
            "SELECT request FROM preparation_jobs WHERE job_id=%s", (session["current_job_id"],)
        ).fetchone()
        if session["current_job_id"]
        else None
    )
    previous = conn.execute(
        """SELECT payload->'questions',payload->>'job_id' FROM application_events WHERE payload->>'session_id'=%s AND payload->>'owner_id'=%s AND payload->>'job_id'=%s
        AND jsonb_array_length(COALESCE(payload->'questions','[]'))>0
        ORDER BY (payload->>'revision')::bigint DESC,(payload->>'state_version')::bigint DESC,occurred_at DESC,event_id DESC LIMIT 1""",
        (str(session["session_id"]), session["owner_id"], str(session["current_job_id"])),
    ).fetchone()
    if not previous:
        return []
    answered = {
        q
        for a in (row[0].get("owner_answers", []) if row else [])
        if a["question_job_id"] == previous[1]
        for q in a["questions"]
    }
    current = previous[0]
    return [q for q in current if q not in answered]


def access_message(details, timezone):
    code = details.get("error_code")
    if code == "writer_daily_budget":
        wait = details.get("wait_until")
        if wait:
            at = datetime.fromisoformat(wait.replace("Z", "+00:00"))
        else:
            at = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(
                days=1
            )
        return (
            "Paused: local daily CV allowance reached. Next automatic retry: "
            + at.astimezone(ZoneInfo(timezone)).strftime("%d %b %H:%M")
            + " "
            + timezone
            + ". Repeating the same request will not bypass this allowance."
        )
    if code == "codex_quota":
        return "Waiting for your model account usage limit to reset. Your answers are saved."
    if code == "codex_chatgpt_login_required":
        return "The saved model connection needs to be signed in again. Your answers are saved."
    return "Waiting for model access. Your request and answers are saved."


def prompt_questions(conn, session, config, now):
    from .preparation_repository import queue_text, action_button, session_reply_part

    if (
        session["generation_state"] not in {"waiting_information", "waiting_access", "failed"}
        or not session["current_job_id"]
    ):
        return False
    questions = unanswered_questions(conn, session)[:3]
    if not questions:
        return False
    existing = conn.execute(
        "SELECT p.part_id FROM preparation_prompts p WHERE p.session_id=%s AND p.job_id=%s AND p.kind='cv_questions' AND p.consumed_at IS NULL",
        (session["session_id"], session["current_job_id"]),
    ).fetchone()
    if existing:
        return True
    text = "Please answer these CV questions in your own words:\n" + "\n".join(
        "• " + q for q in questions
    )
    text += "\nReply with information you confirm is accurate (up to 4000 characters). For employment details, include the employer and period. Your answer will be saved for this CV request."
    part = queue_text(
        conn,
        config,
        session["session_id"],
        text[:4000],
        now,
        role="cv_questions",
        reply_part_id=session_reply_part(conn, session),
        markup={
            "force_reply": True,
            "inline_keyboard": [
                [
                    action_button(
                        conn, config, "Cancel", "dismiss", now, session_id=session["session_id"]
                    )
                ]
            ],
        },
    )
    conn.execute(
        "INSERT INTO preparation_prompts(part_id,session_id,job_id,kind) VALUES(%s,%s,%s,'cv_questions')",
        (part, session["session_id"], session["current_job_id"]),
    )
    conn.execute(
        "INSERT INTO cv_question_prompts VALUES(%s,%s,%s)",
        (part, session["current_job_id"], Jsonb(questions)),
    )
    return True


def handle_answer(conn, prompt, session, update, config, now):
    from .preparation_repository import request_draft

    if (
        not update.text
        or not update.text.strip()
        or len(update.text) > 4000
        or session["current_job_id"] != prompt[2]
        or session["generation_state"] not in {"waiting_information", "waiting_access", "failed"}
    ):
        return False
    question = conn.execute(
        "SELECT questions FROM cv_question_prompts WHERE part_id=%s", (prompt[0],)
    ).fetchone()
    if not question:
        return False
    if not conn.execute(
        "INSERT INTO bot_updates VALUES(%s,'cv-answer',%s) ON CONFLICT DO NOTHING RETURNING update_id",
        (update.update_id, now),
    ).fetchone():
        return False
    old = conn.execute(
        "SELECT request FROM preparation_jobs WHERE job_id=%s", (prompt[2],)
    ).fetchone()[0]
    prior = [OwnerAnswer.model_validate_json(json.dumps(a)) for a in old.get("owner_answers", [])]
    answer = OwnerAnswer(
        answer_id=uuid4(),
        question_job_id=prompt[2],
        questions=question[0],
        text=update.text,
        confirmed=True,
        recorded_at=now,
    )
    request_draft(
        conn, session["session_id"], config, now, new_revision=True, owner_answers=[*prior, answer]
    )
    conn.execute("UPDATE preparation_prompts SET consumed_at=%s WHERE part_id=%s", (now, prompt[0]))
    retire_part(conn, prompt[0], config, now)
    return True
