"""Independent public-site work and the existing authenticated Hirify adapter."""

from datetime import UTC, datetime

from job_watcher.contracts.content import DescriptionRequest, DescriptionResult, VacancyContent
from job_watcher.infrastructure.jobs import JobFailure
from .original_processor import OriginalProcessor, OriginalReadFailure, CustomOriginalProcessor
from .hirify_processor import HirifyProcessor
from .hirify_normalization import hirify_job_id, normalize_vacancy


class WebProcessor:
    def __init__(self, settings, *, original=None, hirify=None):
        self.settings = settings
        self.original = original or OriginalProcessor(settings.config.content)
        self.custom = CustomOriginalProcessor(settings.config.content)
        self.hirify = hirify
        self.active = None

    def _hirify(self):
        if not self.settings.config.hirify_enabled:
            raise JobFailure("hirify_disabled", terminal=True)
        if self.hirify is None:
            self.hirify = HirifyProcessor(self.settings)
        return self.hirify

    def handle(self, conn, event):
        from job_watcher.contracts.content import CustomDescriptionRequest

        if isinstance(event.payload, CustomDescriptionRequest):
            self.active = self.custom
            return self.custom.handle(conn, event)
        self.active = self.original
        if not isinstance(event.payload, DescriptionRequest):
            self.active = self._hirify()
            return self.active.handle(conn, event)
        req = event.payload
        if not any(
            s.id == req.publication.source_id and s.enabled and s.collection_reviewed
            for s in self.settings.config.sources
        ) and not (
            req.publication.source_id == "hirify-api" and self.settings.config.hirify_enabled
        ):
            self.original._emit(
                conn,
                event,
                self.original._failure_result(event, "source_disabled"),
                datetime.now(UTC),
            )
            return
        ident = hirify_job_id(req.target_url)
        if (
            ident is None
            or not self.settings.config.hirify_enabled
            or not self.settings.config.content.enabled
        ):
            return self.original.handle(conn, event)
        # The supported API remains authoritative for its own vacancy URLs;
        # website restrictions must not redirect those reads to generic HTML.
        adapter = self._hirify()
        try:
            data = adapter.detail(conn, ident, refresh=req.force, notify=req.notify)
        except JobFailure as cause:
            failure = OriginalReadFailure(
                event,
                cause.code,
                retry_after=cause.retry_after,
                reset_at=cause.reset_at,
                defer=cause.defer,
            )
            failure.terminal = cause.terminal
            failure.hirify_cause = cause
            raise failure from None
        url, text = normalize_vacancy(data)
        if hirify_job_id(url) != ident:
            raise JobFailure("hirify_invalid_response", terminal=True)
        now = datetime.now(UTC)
        content = VacancyContent(
            origin="original_page",
            key=req.target_url,
            text=text,
            fetched_at=now,
            source=req.publication,
            parent=req.parent,
            job_url=url,
            adapter="hirify_api",
            notify=req.notify,
        )
        self.original._emit(
            conn,
            event,
            DescriptionResult(
                request_id=req.request_id,
                publication=req.publication,
                target_url=req.target_url,
                outcome="fetched",
                content=content,
            ),
            now,
        )

    def record_failure(self, conn, error, now):
        cause = getattr(error, "hirify_cause", None)
        if cause is not None:
            self._hirify().record_failure(conn, cause, now)
        if isinstance(error, OriginalReadFailure):
            (
                self.custom
                if isinstance(error.request, self.custom.request_type)
                else self.original
            ).record_failure(conn, error, now)
        elif self.active and self.active is not self.original:
            self.active.record_failure(conn, error, now)
