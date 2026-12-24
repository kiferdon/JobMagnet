"""Publish only verified template metadata; resume sources never leave writer storage."""

from uuid import uuid4
from job_watcher.contracts.applications import TemplateCatalog, TemplateChoice
from job_watcher.contracts.events import EventEnvelope
from job_watcher.infrastructure.outbox import enqueue_event
from .templates import TemplateSnapshot

# An owner-created empty file in a template directory removes that template from the
# catalog. Its snapshots stay on disk for requests that already use them.
RETIRED_MARKER = "retired"


def publish_catalog(conn, config, now):
    latest = {}
    for path in config.writer.template_directory.glob("*/*.json"):
        if path.is_symlink() or path.parent.is_symlink() or path.stat().st_mode & 0o077:
            raise ValueError("unsafe template manifest")
        if (path.parent / RETIRED_MARKER).exists():
            continue
        template = TemplateSnapshot.model_validate_json(path.read_bytes())
        item = template.metadata
        if (
            item.owner_id != config.owner_id
            or not template.baseline_pdf
            or not template.compiler_image_id
        ):
            continue
        key = (item.template_id, item.language)
        if key not in latest or latest[key].version < item.version:
            latest[key] = TemplateChoice(
                **item.model_dump(include={"template_id", "version", "language"})
            )
    payload = TemplateCatalog(
        owner_id=config.owner_id,
        templates=sorted(latest.values(), key=lambda t: (t.template_id, t.language)),
    )
    ident = uuid4()
    enqueue_event(
        conn,
        "application.templates.ready",
        EventEnvelope(
            event_id=ident, schema_version=1, occurred_at=now, correlation_id=ident, payload=payload
        ),
    )
    return len(payload.templates)
