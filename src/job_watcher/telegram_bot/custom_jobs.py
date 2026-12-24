"""Owner-requested descriptions, independent of scored matching and digests."""

from uuid import uuid4, uuid5, NAMESPACE_URL
from psycopg.types.json import Jsonb

from job_watcher.contracts.content import CustomDescriptionRequest, CustomDescriptionResult
from job_watcher.contracts.events import EventEnvelope, EventEnvelopeV2
from job_watcher.contracts.applications import ApplicationContextV2, ContentReferenceV2
from job_watcher.infrastructure.outbox import enqueue_event
from .assistant_repository import queue_task_reply
from .control import binding_matches


def request_custom_job(conn, claim, action, ident, config, now):
    from .assistant_cards import _resolve, queue_assistant_job_card
    from job_watcher.contracts.assistant import SendJobCardAction

    if claim.owner_id != config.owner_id or not binding_matches(conn, config):
        raise ValueError("Owner chat binding is required before preparing a job.")
    lookup = SendJobCardAction(kind="send_job_card", key=action.key, url=action.url)
    matches = _resolve(conn, lookup, config.owner_id)
    if len(matches) == 1:
        payload = matches[0][0]
        context = conn.execute(
            "SELECT payload FROM application_contexts WHERE vacancy_id=%s AND vacancy_version=%s",
            (payload["vacancy_id"], payload["vacancy_version"]),
        ).fetchone()
        if (
            context
            and context[0].get("content", {}).get("quality", "complete") == "complete"
            and conn.execute("SELECT processing_current(%s)", (Jsonb(payload),)).fetchone()[0]
        ):
            return queue_assistant_job_card(conn, claim, lookup, config, now)
    conn.execute(
        "INSERT INTO custom_job_requests(request_id,owner_id,task_id,action_key,target_url,created_at) VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        (ident, config.owner_id, claim.task_id, action.key, action.url, now),
    )
    request = CustomDescriptionRequest(
        request_id=ident, owner_id=config.owner_id, target_url=action.url
    )
    enqueue_event(
        conn,
        "custom.description.requested",
        EventEnvelope(
            event_id=ident,
            schema_version=1,
            occurred_at=now,
            correlation_id=claim.task_id,
            payload=request,
        ),
    )
    return {
        "state": "pending",
        "text": "Retrieving the job description. Once ready, choose a template and language, then select Generate PDF.",
    }


def store_custom_result(conn, event, config):
    result = event.payload
    if not isinstance(result, CustomDescriptionResult):
        return False
    if config is None or result.owner_id != config.owner_id:
        return True
    row = conn.execute(
        "SELECT r.task_id,r.action_key,r.target_url,r.state,t.cancel_requested,t.state,t.question,t.plan,t.lease_token FROM custom_job_requests r JOIN assistant_tasks t USING(task_id) WHERE r.request_id=%s AND r.owner_id=%s FOR UPDATE OF r,t",
        (result.request_id, config.owner_id),
    ).fetchone()
    if not row or row[3] != "pending" or row[2] != result.target_url:
        return True
    task_id, key = row[:2]
    if row[4] or row[5] in {"cancelled", "superseded"}:
        conn.execute(
            "UPDATE custom_job_requests SET state='cancelled' WHERE request_id=%s",
            (result.request_id,),
        )
        return True
    if result.retry_after is not None:
        return True
    now = event.occurred_at
    if result.content is None:
        outcome = {
            "state": "failed",
            "text": result.message
            or (
                "The URL is a listing; provide a single job link."
                if result.outcome == "listing"
                else "The job description could not be retrieved."
            ),
        }
        state = "failed"
    else:
        from .preparation_repository import prepare_vacancy, action_button

        content = result.content
        vacancy_id = uuid5(NAMESPACE_URL, "custom-job:" + str(result.request_id))
        context = ApplicationContextV2(
            vacancy_id=vacancy_id,
            vacancy_version=1,
            content=ContentReferenceV2(
                origin=content.origin, canonical_url=content.key, sha256=content.content_sha256
            ),
            fetched_at=content.fetched_at,
            original_url=content.job_url,
        )
        conn.execute(
            "INSERT INTO application_contexts VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
            (vacancy_id, 1, Jsonb(context.model_dump(mode="json"))),
        )
        enqueue_event(
            conn,
            "vacancy.application-context.ready",
            EventEnvelopeV2(
                event_id=uuid4(),
                schema_version=2,
                occurred_at=now,
                correlation_id=event.correlation_id,
                payload=context,
            ),
        )
        snapshot = {
            "vacancy_id": str(vacancy_id),
            "vacancy_version": 1,
            "application_url": content.key,
            "facts": {"title": content.text.splitlines()[0][:500]},
            "profile_results": [],
            "unassessed": True,
        }
        parts = queue_task_reply(
            conn,
            config,
            task_id,
            "custom:" + key,
            snapshot["facts"]["title"]
            + "\n"
            + content.key
            + "\nChoose a template and language, then Generate PDF.",
            now,
            entries=[snapshot],
        )
        prepare_vacancy(
            conn, config, vacancy_id, 1, parts[-1], now, evaluation=snapshot, show_anchor=False
        )
        markup = {
            "inline_keyboard": [
                [
                    action_button(
                        conn,
                        config,
                        "Prepare CV",
                        "select",
                        now,
                        origin_part_id=parts[-1],
                        target=snapshot,
                    )
                ]
            ]
        }
        conn.execute(
            "UPDATE outbound_parts SET reply_markup=%s WHERE part_id=%s", (Jsonb(markup), parts[-1])
        )
        outcome = {
            "state": "applied",
            "text": "Job retrieved. Select Prepare CV, choose template and language, then Generate PDF.",
            "part_ids": [str(p) for p in parts],
            "vacancy_refs": [{"vacancy_id": str(vacancy_id), "vacancy_version": 1}],
        }
        state = "complete"
    conn.execute(
        "UPDATE custom_job_requests SET state=%s,result=%s WHERE request_id=%s",
        (state, Jsonb(result.model_dump(mode="json")), result.request_id),
    )
    conn.execute(
        "UPDATE assistant_actions SET state=%s,outcome=%s WHERE task_id=%s AND action_key=%s AND state IN ('queued','pending')",
        (outcome["state"], Jsonb(outcome), task_id, key),
    )
    from job_watcher.assistant.actions import summarize_outcomes

    outcomes = dict(
        conn.execute(
            "SELECT action_key,outcome FROM assistant_actions WHERE task_id=%s AND outcome IS NOT NULL",
            (task_id,),
        ).fetchall()
    )
    # A child can resolve the parent while historical question text remains.
    # Only the original in-flight interpretation may consult its immutable plan.
    interpreting = row[5] in {"interpreting", "preparing"} and row[8] is not None
    question = row[6] if row[5] == "needs_clarification" or interpreting else None
    if interpreting and not question:
        question = (row[7] or {}).get("question")
    summary = summarize_outcomes(outcomes, question)
    conn.execute(
        "UPDATE assistant_tasks SET result=%s,question=%s,state=CASE WHEN lease_token IS NULL THEN %s ELSE state END,updated_at=%s WHERE task_id=%s",
        (Jsonb(summary), question, summary["state"], now, task_id),
    )
    if state == "failed":
        queue_task_reply(conn, config, task_id, "custom-result:" + key, outcome["text"], now)
    return True
