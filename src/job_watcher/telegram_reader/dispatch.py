"""Reader jobs persist requests; only the existing session resolves messages."""

from job_watcher.contracts.content import DescriptionRequest
from .enrichment import EnrichmentProcessor


class ReaderProcessor:
    def __init__(self, config):
        self.config = config
        self.enrichment = EnrichmentProcessor(config)

    def handle(self, conn, event):
        if isinstance(event.payload, DescriptionRequest):
            from .references import ReferenceProcessor

            return ReferenceProcessor(self.config).handle(conn, event)
        return self.enrichment.handle(conn, event)
