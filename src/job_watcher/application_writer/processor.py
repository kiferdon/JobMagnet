"""Writer-owned idempotent ingestion; external inference is a separate worker."""

from datetime import UTC, datetime
import json

from psycopg.types.json import Jsonb

from job_watcher.contracts.applications import (
    ApplicationContext,
    DraftRequest,
    source_content_reference,
)
from job_watcher.contracts.semantic import ApiVacancyContent
from job_watcher.contracts.content import VacancyContent
from job_watcher.infrastructure.jobs import JobFailure


class WriterProcessor:
    def __init__(self, settings):
        self.settings = settings

    def handle(self, conn, event, now=None):
        now = now or datetime.now(UTC)
        payload = event.payload
        from job_watcher.contracts.filtering import ProcessingDecision

        if isinstance(payload, ProcessingDecision):
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('application-writer-claim'))")
            conn.execute(
                """INSERT INTO vacancy_processing_fences VALUES(%s,%s,%s)
                ON CONFLICT(vacancy_id) DO UPDATE SET sequence=GREATEST(vacancy_processing_fences.sequence,EXCLUDED.sequence),
                invalidated_through=GREATEST(vacancy_processing_fences.invalidated_through,EXCLUDED.invalidated_through)""",
                (payload.vacancy_id, payload.sequence, payload.invalidated_through),
            )
            from .repository import _fail
            from job_watcher.contracts.applications import parse_draft_request

            for (raw,) in conn.execute(
                """SELECT request FROM draft_jobs WHERE request->>'request_version'='4'
                AND request->'context'->>'vacancy_id'=%s
                AND (request->'context'->>'vacancy_version')::bigint<=(SELECT invalidated_through FROM vacancy_processing_fences WHERE vacancy_id=%s)
                AND state IN ('queued','processing','waiting_content','waiting_information','waiting_access') FOR UPDATE""",
                (str(payload.vacancy_id), payload.vacancy_id),
            ).fetchall():
                _fail(conn, parse_draft_request(raw), "application_context_stale", now)
            return
        from job_watcher.contracts.assistant import OwnerPreferenceChanged

        if isinstance(payload, OwnerPreferenceChanged):
            if payload.preference.domain != "cv":
                return
            from .preferences import apply_cv_preference

            return apply_cv_preference(conn, payload, self.settings.config, now)
        from job_watcher.contracts.content import CustomDescriptionResult

        if isinstance(payload, CustomDescriptionResult):
            if payload.content is not None:
                from .content import store_general_content

                store_general_content(conn, payload.content)
            return
        if isinstance(payload, VacancyContent):
            from .content import store_general_content

            store_general_content(conn, payload)
        elif isinstance(payload, ApiVacancyContent):
            ref = source_content_reference(payload.text, payload.application_url)
            conn.execute(
                """INSERT INTO source_contents VALUES(%s,%s,%s,%s)
                ON CONFLICT DO NOTHING""",
                (ref.canonical_url, ref.sha256, payload.text, payload.fetched_at),
            )
        elif isinstance(payload, ApplicationContext):
            value = payload.model_dump(mode="json")
            previous = conn.execute(
                "SELECT payload FROM application_contexts WHERE vacancy_id=%s AND vacancy_version=%s",
                (payload.vacancy_id, payload.vacancy_version),
            ).fetchone()
            if previous and previous[0] != value:
                raise JobFailure("application_context_conflict", terminal=True)
            conn.execute(
                "INSERT INTO application_contexts VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
                (payload.vacancy_id, payload.vacancy_version, Jsonb(value)),
            )
        elif isinstance(payload, DraftRequest):
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('application-writer-claim'))")
            if payload.owner_id != self.settings.config.owner_id:
                raise JobFailure("application_owner_mismatch", terminal=True)
            previous = conn.execute(
                "SELECT request FROM draft_jobs WHERE job_id=%s", (payload.job_id,)
            ).fetchone()
            value = payload.model_dump(mode="json")
            if previous:
                if (
                    type(payload)
                    .model_validate_json(json.dumps(previous[0]))
                    .model_dump(mode="json")
                    != value
                ):
                    raise JobFailure("application_request_conflict", terminal=True)
                return
            if payload.parent_job_id:
                parent = conn.execute(
                    "SELECT owner_id,session_id,revision,state FROM draft_jobs WHERE job_id=%s",
                    (payload.parent_job_id,),
                ).fetchone()
                if not parent:
                    raise JobFailure("application_parent_pending", retry_after=30, defer=True)
                if parent[:3] != (payload.owner_id, payload.session_id, payload.revision - 1):
                    raise JobFailure("application_parent_mismatch", terminal=True)
                if parent[3] not in {"ready", "failed", "waiting_information", "waiting_access"}:
                    raise JobFailure("application_parent_pending", retry_after=30, defer=True)
                if parent[3] in {"waiting_information", "waiting_access"}:
                    conn.execute(
                        "UPDATE draft_jobs SET state='superseded',lease_token=NULL,lease_until=NULL WHERE job_id=%s",
                        (payload.parent_job_id,),
                    )
            for answer in getattr(payload, "owner_answers", []):
                if not conn.execute(
                    "SELECT 1 FROM draft_jobs WHERE job_id=%s AND owner_id=%s AND session_id=%s",
                    (answer.question_job_id, payload.owner_id, payload.session_id),
                ).fetchone():
                    raise JobFailure("application_answer_scope_mismatch", terminal=True)
            conn.execute(
                """INSERT INTO draft_jobs(job_id,owner_id,session_id,revision,request,next_attempt_at,created_at)
                VALUES(%s,%s,%s,%s,%s,%s,%s)""",
                (
                    payload.job_id,
                    payload.owner_id,
                    payload.session_id,
                    payload.revision,
                    Jsonb(value),
                    now,
                    now,
                ),
            )
        else:
            raise JobFailure("unsupported_writer_event", terminal=True)
