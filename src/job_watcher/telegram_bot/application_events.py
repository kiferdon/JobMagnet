"""Bot-owned immutable application context and ordered result inbox."""

from psycopg.types.json import Jsonb

from job_watcher.contracts.applications import (
    ApplicationContext,
    ApplicationContextV2,
    DraftProgress,
    DraftCompleted,
    DraftFailed,
    TemplateCatalog,
)


def store_application_event(conn, event, config=None):
    from .custom_jobs import store_custom_result

    if store_custom_result(conn, event, config):
        return True
    payload = event.payload
    if isinstance(payload, ApplicationContext):
        if isinstance(payload, ApplicationContextV2):
            previous = conn.execute(
                "SELECT payload FROM application_contexts WHERE vacancy_id=%s AND vacancy_version=%s",
                (payload.vacancy_id, payload.vacancy_version),
            ).fetchone()
            if previous and previous[0] != payload.model_dump(mode="json"):
                from job_watcher.infrastructure.jobs import JobFailure

                raise JobFailure("application_context_conflict", terminal=True)
        conn.execute(
            "INSERT INTO application_contexts VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
            (payload.vacancy_id, payload.vacancy_version, Jsonb(payload.model_dump(mode="json"))),
        )
    elif isinstance(payload, TemplateCatalog):
        conn.execute(
            """INSERT INTO resume_catalog VALUES(%s,%s,%s) ON CONFLICT(owner_id) DO UPDATE
        SET templates=EXCLUDED.templates,published_at=EXCLUDED.published_at WHERE resume_catalog.published_at<=EXCLUDED.published_at""",
            (
                payload.owner_id,
                Jsonb([t.model_dump(mode="json") for t in payload.templates]),
                event.occurred_at,
            ),
        )
    elif isinstance(payload, (DraftProgress, DraftCompleted, DraftFailed)):
        conn.execute(
            "INSERT INTO application_events VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (
                event.event_id,
                type(payload).__name__,
                Jsonb(payload.model_dump(mode="json")),
                event.occurred_at,
            ),
        )
        if config is not None:
            from .preparation_actions import reconcile_application_event

            reconcile_application_event(conn, payload, config, event.occurred_at)
    else:
        return False
    return True
