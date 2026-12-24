"""Allowlisted synthetic ingestion; no external account or network client."""

from job_watcher.contracts.publications import PublicationInput
from job_watcher.infrastructure.database import transaction
from .repository import persist_publication


def validate_source(config, source_id):
    source = next((source for source in config.sources if source.id == source_id), None)
    if source is None or not source.enabled or source.type != "telegram":
        raise ValueError("source is disabled, unknown, or belongs to another reader")
    return source


def submit_fixture(settings, publication: PublicationInput, *, correlation_id=None):
    if settings.service != "telegram_reader":
        raise ValueError("wrong reader service")
    publication = PublicationInput.model_validate_json(publication.model_dump_json())
    validate_source(settings.config, publication.source_id)
    with transaction(settings.database) as conn:
        return persist_publication(conn, publication, correlation_id)
