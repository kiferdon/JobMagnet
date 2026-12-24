"""Durable Hirify reads, cached descriptions and account-wide stop conditions."""

from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

from psycopg.types.json import Jsonb

from job_watcher.contracts.base import utc_timestamp
from job_watcher.contracts.events import EventEnvelopeV2
from job_watcher.contracts.live import PublicationV2
from job_watcher.contracts.hirify import HirifyWebhookJob
from job_watcher.infrastructure.database import transaction
from job_watcher.infrastructure.jobs import JobFailure
from job_watcher.infrastructure.outbox import enqueue_event
from .hirify_api import HirifyClient, HirifyError
from .hirify_normalization import hirify_job_id, normalize_vacancy


def ready_delay(settings, now):
    with transaction(settings.database) as conn:
        row = conn.execute(
            "SELECT next_request_at,blocked_code FROM hirify_api_state WHERE singleton"
        ).fetchone()
    if row[1]:
        return 30
    return max(0, (row[0] - now).total_seconds()) if row[0] else 0


class HirifyProcessor:
    def __init__(self, settings, client=None):
        self.settings = settings
        self.config = settings.config
        self.client = client or HirifyClient(
            self.config.hirify_credentials_file, timeout=self.config.hirify_request_timeout_seconds
        )

    def handle(self, conn, event):
        from job_watcher.contracts.application_links import ApplicationLinkRequest

        if isinstance(event.payload, ApplicationLinkRequest):
            from .application_links import handle_request

            return handle_request(self, conn, event)
        publication = event.payload
        if isinstance(publication, HirifyWebhookJob):
            return self.handle_webhook(conn, event)
        if not isinstance(publication, PublicationV2):
            raise ValueError("Hirify enrichment requires V2 input")
        if not any(
            s.id == publication.source_id and s.enabled and s.collection_reviewed
            for s in self.config.sources
        ):
            return
        ids = {hirify_job_id(url) for url in publication.candidate_urls} - {None}
        if len(ids) != 1:
            raise JobFailure("hirify_ambiguous_link", terminal=True)
        ident = next(iter(ids))
        data = self.detail(conn, ident, publication.source_edited_at)
        url, text = normalize_vacancy(data)
        value = publication.model_dump(mode="json")
        value.update(text=text, application_url=url, content_hash=None)
        enriched = PublicationV2.model_validate_json(json.dumps(value))
        enqueue_event(
            conn,
            "publication.enriched",
            EventEnvelopeV2(
                event_id=uuid4(),
                schema_version=2,
                occurred_at=datetime.now(UTC),
                correlation_id=event.correlation_id,
                payload=enriched,
            ),
        )

    def account(self, conn, now, row):
        account = row[3]
        if row[2] is None or now - row[2] >= timedelta(minutes=5):
            account = self.client.request("GET", "/me")
            if not isinstance(account, dict) or not isinstance(account.get("quota"), dict):
                raise HirifyError("hirify_invalid_response")
            conn.execute(
                "UPDATE hirify_api_state SET account=%s,last_account_check_at=%s WHERE singleton",
                (Jsonb(account), now),
            )
        quota = account.get("quota", {})
        for action in ("read", "requests"):
            if quota.get(action, {}).get("remaining", 0) <= 0:
                reset = quota.get(action, {}).get("reset_at") or quota.get("requests", {}).get(
                    "reset_at"
                )
                try:
                    reset = utc_timestamp(datetime.fromisoformat(reset))
                except (ValueError, TypeError):
                    raise JobFailure("hirify_quota_unknown", terminal=True) from None
                raise HirifyError(
                    "hirify_quota_exhausted", status=429, reset_at=reset, retry_after=60
                )
        return account

    def detail(self, conn, ident, edited_at=None, *, refresh=False, notify=True):
        now = datetime.now(UTC)
        row = conn.execute(
            "SELECT next_request_at,blocked_code,last_account_check_at,account FROM hirify_api_state WHERE singleton FOR UPDATE"
        ).fetchone()
        if row[1]:
            raise JobFailure(row[1], retry_after=3600, defer=True)
        if row[0] and row[0] > now:
            raise JobFailure("hirify_cooldown", reset_at=row[0], defer=True)
        cached = conn.execute(
            "SELECT fetched_at,payload FROM hirify_cache WHERE vacancy_id=%s", (ident,)
        ).fetchone()
        fresh = (
            cached
            and not refresh
            and now - cached[0] < timedelta(seconds=self.config.hirify_cache_seconds)
            and (edited_at is None or edited_at <= cached[0])
        )
        if fresh:
            data = cached[1]
        else:
            account = self.account(conn, now, row)
            quota = account.get("quota", {})
            data = self.client.read_vacancy(ident)
            for action in ("read", "requests"):
                quota[action]["remaining"] = max(0, quota[action]["remaining"] - 1)
                quota[action]["used"] = quota[action].get("used", 0) + 1
            meta = getattr(self.client, "last_meta", {})
            returned_quota = meta.get("quota") if isinstance(meta, dict) else None
            if isinstance(returned_quota, dict) and returned_quota.get("action") == "vacancy_opens":
                quota["read"].update(returned_quota)
            conn.execute(
                "UPDATE hirify_api_state SET account=%s,next_request_at=%s,last_error_code=NULL WHERE singleton",
                (
                    Jsonb(account),
                    datetime.now(UTC)
                    + timedelta(seconds=self.config.hirify_minimum_interval_seconds),
                ),
            )
            conn.execute(
                "INSERT INTO hirify_cache VALUES(%s,%s,%s) ON CONFLICT(vacancy_id) DO UPDATE SET fetched_at=EXCLUDED.fetched_at,payload=EXCLUDED.payload",
                (ident, datetime.now(UTC), Jsonb(data)),
            )
        from .company_links import enrich_company_links

        data = enrich_company_links(conn, data, self.config)
        url, _ = normalize_vacancy(data)
        if hirify_job_id(url) != ident:
            raise HirifyError("hirify_invalid_response")
        publish_content(conn, data, notify=notify)
        conn.execute(
            "INSERT INTO hirify_job_ids VALUES(%s,%s) ON CONFLICT(slug) DO UPDATE SET vacancy_id=EXCLUDED.vacancy_id",
            (data["slug"], ident),
        )
        return data

    def handle_webhook(self, conn, event):
        item = event.payload
        row = conn.execute(
            "SELECT vacancy_id FROM hirify_job_ids WHERE slug=%s", (item.slug,)
        ).fetchone()
        if row:
            ident = row[0]
        else:
            # A webhook supplies a slug, while the machine contract requires a
            # numeric read ID. Resolve through current feed cards, never a guessed API.
            state = conn.execute(
                "SELECT next_request_at,blocked_code,last_account_check_at,account FROM hirify_api_state WHERE singleton FOR UPDATE"
            ).fetchone()
            now = datetime.now(UTC)
            if state[1] or (state[0] and state[0] > now):
                raise JobFailure(
                    state[1] or "hirify_cooldown", reset_at=state[0], retry_after=30, defer=True
                )
            account = self.account(conn, now, state)
            ident = None
            # New/reopened matches are recent. Bound lookup to two feed pages;
            # an unresolved identity is explicit failed work rather than a catalogue scan.
            for feed_id in item.feed_ids[:2]:
                cards = self.client.request(
                    "GET", f"/feeds/{feed_id}/vacancies", query={"page": 1, "per_page": 50}
                )
                account["quota"]["requests"]["remaining"] -= 1
                account["quota"]["requests"]["used"] = (
                    account["quota"]["requests"].get("used", 0) + 1
                )
                if not isinstance(cards, list):
                    raise HirifyError("hirify_invalid_response")
                for card in cards:
                    if (
                        isinstance(card, dict)
                        and type(card.get("vacancy_id")) is int
                        and card["vacancy_id"] > 0
                        and isinstance(card.get("slug"), str)
                    ):
                        conn.execute(
                            "INSERT INTO hirify_job_ids VALUES(%s,%s) ON CONFLICT(slug) DO UPDATE SET vacancy_id=EXCLUDED.vacancy_id",
                            (card["slug"], card["vacancy_id"]),
                        )
                        if card["slug"] == item.slug:
                            ident = card["vacancy_id"]
                if ident is not None:
                    break
            conn.execute(
                "UPDATE hirify_api_state SET account=%s WHERE singleton", (Jsonb(account),)
            )
            if ident is None:
                raise JobFailure("hirify_identity_unresolved", terminal=True)
        data = self.detail(conn, ident, refresh=item.is_reopen)
        if data.get("slug") != item.slug:
            raise HirifyError("hirify_invalid_response")
        if data.get("has_applied") or data.get("in_tracker"):
            return
        url, text = normalize_vacancy(data)
        head = conn.execute(
            "SELECT p.source_revision,p.content_hash,p.payload FROM publication_heads h JOIN publications p USING(source_id,external_id,source_revision) WHERE h.source_id='hirify-api' AND h.external_id=%s FOR UPDATE OF h",
            (str(ident),),
        ).fetchone()
        publication = PublicationV2(
            source_id="hirify-api",
            source_type="web",
            external_id=str(ident),
            source_revision=head[0] + 1 if head else 1,
            text=text,
            application_url=url,
            publication_url=url,
            candidate_urls=[url],
            discovered_at=item.delivered_at,
        )
        if head and head[1] == publication.content_hash:
            return
        if head:
            value = publication.model_dump(mode="json")
            value.update(discovered_at=head[2]["discovered_at"])
            publication = PublicationV2.model_validate_json(json.dumps(value))
        sequence = conn.execute(
            "INSERT INTO publications(source_id,external_id,source_revision,content_hash,payload) VALUES(%s,%s,%s,%s,%s) RETURNING ingest_sequence",
            (
                publication.source_id,
                publication.external_id,
                publication.source_revision,
                publication.content_hash,
                Jsonb(publication.model_dump(mode="json")),
            ),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO publication_heads VALUES(%s,%s,%s) ON CONFLICT(source_id,external_id) DO UPDATE SET source_revision=EXCLUDED.source_revision",
            (publication.source_id, publication.external_id, publication.source_revision),
        )
        conn.execute(
            "INSERT INTO source_cursors VALUES(%s,%s) ON CONFLICT(source_id) DO UPDATE SET ingest_sequence=EXCLUDED.ingest_sequence",
            (publication.source_id, sequence),
        )
        enqueue_event(
            conn,
            "publication.observed",
            EventEnvelopeV2(
                event_id=uuid4(),
                schema_version=2,
                occurred_at=datetime.now(UTC),
                correlation_id=event.correlation_id,
                payload=publication,
            ),
        )

    def record_failure(self, conn, error, now):
        if not isinstance(error, JobFailure):
            return
        if error.defer and error.code == "hirify_cooldown":
            # Waiting on a stored gate is not another API failure. Extending
            # that gate here lets competing deferred jobs keep it closed.
            return
        blocked = getattr(error, "status", 0) in {401, 403} or error.code in {
            "hirify_unauthenticated",
            "hirify_missing_ability",
            "hirify_access_restricted",
            "hirify_action_required",
            "hirify_quota_unknown",
        }
        cooldown = max(now + timedelta(seconds=max(error.retry_after, 2)), error.reset_at or now)
        conn.execute(
            "UPDATE hirify_api_state SET next_request_at=%s,blocked_code=%s,last_error_code=%s,notice=%s WHERE singleton",
            (
                cooldown,
                error.code if blocked else None,
                error.code,
                Jsonb(getattr(error, "notice", None)),
            ),
        )


def publish_content(conn, data, *, notify=True):
    """Emit content fetched from this API, never a Telegram body's embedded marker."""
    from job_watcher.contracts.events import EventEnvelopeV2
    from job_watcher.contracts.semantic import ApiVacancyContentV2
    from .vacancy_links import extract_original_vacancy_url

    url, text = normalize_vacancy(data)
    fetched = conn.execute(
        "SELECT fetched_at FROM hirify_cache WHERE vacancy_id=%s", (data["vacancy_id"],)
    ).fetchone()
    now = datetime.now(UTC)
    enqueue_event(
        conn,
        "vacancy.content.ready",
        EventEnvelopeV2(
            event_id=uuid4(),
            schema_version=2,
            occurred_at=now,
            correlation_id=uuid4(),
            payload=ApiVacancyContentV2(
                application_url=url,
                text=text,
                fetched_at=fetched[0] if fetched else now,
                notify=notify,
                original_url=extract_original_vacancy_url(data),
            ),
        ),
    )


def publish_cached_content(conn, limit=100, after=0):
    if type(limit) is not int or not 1 <= limit <= 1000 or type(after) is not int or after < 0:
        raise ValueError("invalid API content page")
    rows = conn.execute(
        "SELECT vacancy_id,payload FROM hirify_cache WHERE vacancy_id>%s ORDER BY vacancy_id LIMIT %s",
        (after, limit),
    ).fetchall()
    for _, data in rows:
        publish_content(conn, data, notify=False)
    return dict(
        published=len(rows), next_after=rows[-1][0] if rows else after, complete=len(rows) < limit
    )
