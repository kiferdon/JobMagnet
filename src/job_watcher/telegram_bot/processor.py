"""Ordered evaluation history and atomic, idempotent urgent delivery."""

import json
from uuid import uuid4

from psycopg.types.json import Jsonb

from job_watcher.contracts.matching import EvaluationPayload

from .rendering import render_notification


class NotificationProcessor:
    def __init__(self, owner_id: str):
        self.owner_id = owner_id

    def handle(self, conn, event):
        from .application_events import store_application_event

        if store_application_event(conn, event):
            return
        evaluation = event.payload
        if not isinstance(evaluation, EvaluationPayload):
            raise ValueError("notification requires an evaluation")
        vacancy_id, version = evaluation.vacancy_id, evaluation.vacancy_version
        payload = evaluation.model_dump(mode="json")
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(vacancy_id),))
        previous = conn.execute(
            "SELECT payload FROM evaluations WHERE vacancy_id=%s AND vacancy_version=%s",
            (vacancy_id, version),
        ).fetchone()
        if previous:
            if previous[0] != payload:
                raise ValueError("conflicting evaluation version")
            return
        conn.execute(
            "INSERT INTO evaluations (vacancy_id,vacancy_version,payload) VALUES (%s,%s,%s)",
            (vacancy_id, version, Jsonb(payload)),
        )
        head = conn.execute(
            "SELECT vacancy_version FROM evaluation_heads WHERE vacancy_id=%s", (vacancy_id,)
        ).fetchone()
        if head and head[0] >= version:
            return
        conn.execute(
            """INSERT INTO evaluation_heads VALUES (%s,%s) ON CONFLICT (vacancy_id)
            DO UPDATE SET vacancy_version=EXCLUDED.vacancy_version""",
            (vacancy_id, version),
        )
        conn.execute("DELETE FROM pending_candidates WHERE vacancy_id=%s", (vacancy_id,))
        if any(result.category == "potential" for result in evaluation.profile_results):
            conn.execute(
                "INSERT INTO pending_candidates VALUES (%s,%s,%s)",
                (vacancy_id, version, Jsonb(payload)),
            )
        if not any(result.category == "strong" for result in evaluation.profile_results):
            return
        delivery_id = uuid4()
        inserted = conn.execute(
            """INSERT INTO deliveries (delivery_id,owner_id,vacancy_id,vacancy_version,delivery_kind)
            VALUES (%s,%s,%s,%s,'urgent') ON CONFLICT (owner_id,vacancy_id,delivery_kind,transport)
            DO NOTHING RETURNING delivery_id""",
            (delivery_id, self.owner_id, vacancy_id, version),
        ).fetchone()
        if inserted:
            conn.execute(
                "INSERT INTO local_messages VALUES (%s,%s)",
                (delivery_id, render_notification(evaluation)),
            )


class LiveNotificationProcessor:
    """Accept evaluation history and plan sends; never call a network in a job."""

    def __init__(self, config):
        self.config = config

    def handle(self, conn, event):
        from job_watcher.contracts.live import EvaluationV2
        from job_watcher.contracts.filtering import ProcessingDecision

        from job_watcher.contracts.health import HealthReportComputed
        from job_watcher.contracts.incidents import ReaderScanIncident

        if isinstance(event.payload, ReaderScanIncident):
            from datetime import UTC, datetime
            from .incidents import accept_reader_incident

            accept_reader_incident(conn, event, self.config, datetime.now(UTC))
            return

        if isinstance(event.payload, HealthReportComputed):
            from datetime import UTC, datetime
            from .health_report import accept_health_report

            accept_health_report(conn, event, self.config, datetime.now(UTC))
            return
        if isinstance(event.payload, ProcessingDecision):
            from .filtering import accept_processing_decision

            accept_processing_decision(conn, event.payload)
            return
        from job_watcher.contracts.feedback_learning import FeedbackInterpreted

        from job_watcher.contracts.assistant import OwnerPreferenceApplied

        if isinstance(event.payload, OwnerPreferenceApplied):
            from .owner_preferences import accept_preference_applied

            accept_preference_applied(conn, event.payload, self.config, event.occurred_at)
            return
        if isinstance(event.payload, FeedbackInterpreted):
            from .feedback_learning import accept_learning_result

            accept_learning_result(conn, event.payload, self.config, event.occurred_at)
            return
        from job_watcher.contracts.application_links import ApplicationLinkResolved

        if isinstance(event.payload, ApplicationLinkResolved):
            from .application_links import accept_link_result

            accept_link_result(conn, event.payload, self.config, event.occurred_at)
            return
        from .delivery_repository import plan_delivery
        from .application_events import store_application_event

        if store_application_event(conn, event, self.config):
            return

        evaluation = event.payload
        if isinstance(evaluation, EvaluationPayload):
            NotificationProcessor(self.config.owner_id).handle(conn, event)
            return
        if not isinstance(evaluation, EvaluationV2):
            raise ValueError("notification requires an evaluation")
        vacancy_id, version = evaluation.vacancy_id, evaluation.vacancy_version
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(vacancy_id),))
        payload = evaluation.model_dump(mode="json")
        if not conn.execute("SELECT processing_current(%s)", (Jsonb(payload),)).fetchone()[0]:
            return
        existing = conn.execute(
            "SELECT payload FROM evaluations WHERE vacancy_id=%s AND vacancy_version=%s",
            (vacancy_id, version),
        ).fetchone()
        if existing:
            # Older stored evaluations omit optional facts introduced later.
            # Compare the same validated model on both sides of a replay.
            stored = type(evaluation).model_validate_json(json.dumps(existing[0]))
            if stored.model_dump(mode="json") != payload:
                raise ValueError("conflicting evaluation version")
            return
        conn.execute(
            "INSERT INTO evaluations(vacancy_id,vacancy_version,payload,payload_schema_version) VALUES(%s,%s,%s,%s)",
            (vacancy_id, version, Jsonb(payload), event.schema_version),
        )
        head = conn.execute(
            "SELECT vacancy_version FROM evaluation_heads WHERE vacancy_id=%s", (vacancy_id,)
        ).fetchone()
        if head and head[0] >= version:
            return
        conn.execute(
            """INSERT INTO evaluation_heads VALUES(%s,%s) ON CONFLICT(vacancy_id)
            DO UPDATE SET vacancy_version=EXCLUDED.vacancy_version""",
            (vacancy_id, version),
        )
        conn.execute("DELETE FROM pending_candidates WHERE vacancy_id=%s", (vacancy_id,))
        if any(result.category in ("strong", "potential") for result in evaluation.profile_results):
            conn.execute(
                "INSERT INTO pending_candidates VALUES(%s,%s,%s)",
                (vacancy_id, version, Jsonb(payload)),
            )
        plan_delivery(
            conn,
            evaluation,
            self.config,
            origin_event_id=event.event_id,
            correlation_id=event.correlation_id,
        )
        from .monitor_repository import dirty_monitor

        dirty_monitor(conn)
