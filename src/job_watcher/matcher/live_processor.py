"""Live extraction, mixed-schema observation history, and explicit rechecks."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
import json
from uuid import uuid4

from psycopg.types.json import Jsonb

from job_watcher.contracts.events import EventEnvelopeV2, EventEnvelopeV3
from job_watcher.contracts.scored import EvaluationV3
from job_watcher.domain.scoring import evaluate_scored, SCORING_VERSION
from .feed import capture_receipt, associate_receipts, seed_receipts
from job_watcher.contracts.live import CompensationRange, EvaluationV2, FactsV2, PublicationV2
from job_watcher.contracts.publications import PublicationPayload
from job_watcher.domain.extraction import (
    EXTRACTOR_VERSION,
    extract_facts,
    normalized,
    select_application_url,
)
from job_watcher.domain.evaluation_live import evaluate_live
from job_watcher.infrastructure.outbox import enqueue_event
from .repository import current_observations, observe, persist_evaluation, register_profiles


def effective_aliases(profiles, aliases):
    result = deepcopy(aliases or {})
    for profile in profiles:
        for rule in profile.required + profile.preferences + profile.stop_factors:
            if isinstance(rule.operand, list):
                for value in rule.operand:
                    result.setdefault(rule.field, {}).setdefault(value, [])
    return result


def facts_from_observation(publication, aliases):
    if isinstance(publication, PublicationV2):
        return extract_facts(publication, aliases)
    legacy = publication.facts.model_dump()
    if publication.facts.compensation:
        pay = publication.facts.compensation
        legacy["compensation"] = CompensationRange(
            minimum=pay.amount,
            maximum=pay.amount,
            currency=pay.currency,
            period=pay.period,
            basis=pay.basis,
        )
    return FactsV2(**legacy, extractor_version="structured-v1")


def application_link(publication):
    if isinstance(publication, PublicationV2):
        return select_application_url(
            [publication.application_url]
            if publication.application_url
            else publication.candidate_urls
        )
    return publication.source_url


def build_live_evaluation(
    vacancy_id,
    version,
    publications,
    profiles,
    aliases=None,
    *,
    notify=True,
    now=None,
    scored=False,
):
    aliases = effective_aliases(profiles, aliases)
    observations = [(p, facts_from_observation(p, aliases)) for p in publications]
    values, evidence, provenance = {}, {}, {}
    for field in FactsV2.model_fields:
        if field in {"evidence", "extractor_version"}:
            continue
        known = [
            (p, facts, getattr(facts, field))
            for p, facts in observations
            if getattr(facts, field) is not None
        ]
        if field == "work_authorization":
            observed = [
                (p, facts, getattr(facts, field))
                for p, facts in observations
                if getattr(facts, field) is not None or field in facts.evidence
            ]
            if observed:
                # The key preserves an unresolved explicit condition even when
                # structured legacy observations have no text-span evidence.
                evidence[field] = [
                    span for _, facts, _ in observed for span in facts.evidence.get(field, [])
                ]
            if len(observed) != len(known) or (
                known and any(normalized(item[2]) != normalized(known[0][2]) for item in known)
            ):
                provenance[field] = sorted(
                    {p.source_id + "/" + p.external_id for p, _, _ in observed}
                )
                continue
        provenance[field] = sorted({p.source_id + "/" + p.external_id for p, _, _ in known})
        if known and all(normalized(item[2]) == normalized(known[0][2]) for item in known):
            values[field] = known[0][2]
            evidence[field] = [
                span for _, facts, _ in known for span in facts.evidence.get(field, [])
            ]
    facts = FactsV2(**values, evidence=evidence, extractor_version=EXTRACTOR_VERSION)
    urls = {application_link(p) for p in publications if application_link(p)}
    publication_urls = sorted(
        {
            p.publication_url
            for p in publications
            if isinstance(p, PublicationV2) and p.publication_url
        }
    )
    published = [p.published_at for p in publications if p.published_at]
    model = EvaluationV3 if scored else EvaluationV2
    evaluator = evaluate_scored if scored else evaluate_live
    return model(
        vacancy_id=vacancy_id,
        vacancy_version=version,
        facts=facts,
        application_url=next(iter(urls)) if len(urls) == 1 else None,
        publication_urls=publication_urls,
        published_at=min(published) if published else None,
        discovered_at=min(p.discovered_at for p in publications),
        evaluated_at=now or datetime.now(UTC),
        profile_results=[evaluator(facts, p) for p in profiles if p.enabled],
        provenance=provenance,
        notify=notify,
    )


def input_fingerprint(publications, profiles, aliases):
    value = {
        "observations": sorted((p.source_id, p.external_id, p.content_hash) for p in publications),
        "profiles": [p.model_dump(mode="json") for p in sorted(profiles, key=lambda p: p.id)],
        "extractor": EXTRACTOR_VERSION,
        "aliases": aliases,
    }
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def save_live_evaluation(
    conn,
    vacancy_id,
    version,
    publications,
    profiles,
    aliases,
    correlation_id,
    notify=True,
    scored=False,
):
    fingerprint = sha256(
        (
            input_fingerprint(publications, profiles, aliases)
            + str(notify)
            + (SCORING_VERSION if scored else "")
        ).encode()
    ).hexdigest()
    previous = conn.execute(
        "SELECT input_fingerprint FROM live_evaluations WHERE vacancy_id=%s AND vacancy_version=%s",
        (vacancy_id, version),
    ).fetchone()
    invalidated = conn.execute(
        "SELECT invalidated_through FROM vacancy_processing WHERE vacancy_id=%s", (vacancy_id,)
    ).fetchone()
    if previous and previous[0] == fingerprint and (not invalidated or invalidated[0] < version):
        return False
    evaluation = build_live_evaluation(
        vacancy_id, version + 1, publications, profiles, aliases, notify=notify, scored=scored
    )
    persist_evaluation(conn, evaluation)
    conn.execute(
        "INSERT INTO live_evaluations VALUES (%s,%s,%s,%s)",
        (vacancy_id, version + 1, fingerprint, Jsonb(evaluation.model_dump(mode="json"))),
    )
    enqueue_event(
        conn,
        "vacancy.evaluated",
        (EventEnvelopeV3 if scored else EventEnvelopeV2)(
            event_id=uuid4(),
            schema_version=3 if scored else 2,
            occurred_at=evaluation.evaluated_at,
            correlation_id=correlation_id,
            payload=evaluation,
        ),
    )
    return True


class LiveMatcherProcessor:
    def __init__(
        self,
        profiles,
        aliases=None,
        *,
        scored=False,
        codex=None,
        owner_id=None,
        admission=None,
        content=None,
    ):
        self.profiles = tuple(profiles)
        self.aliases = effective_aliases(self.profiles, aliases)
        self.scored = scored
        self.codex = codex
        self.owner_id = owner_id
        from job_watcher.config_filtering import AdmissionSettings

        self.admission = admission or AdmissionSettings()
        from job_watcher.config_content import ContentSettings

        self.content = content or ContentSettings()

    def handle(self, conn, event):
        from job_watcher.contracts.semantic import ApiVacancyContent
        from .semantic_repository import accept_content, enqueue_vacancy
        from job_watcher.contracts.applications import VacancyFeedback, MatchFeedback

        from job_watcher.contracts.assistant import OwnerPreferenceChanged
        from job_watcher.contracts.search_settings import OwnerSearchSettingsChanged

        from job_watcher.contracts.health import HealthReportRequested

        if isinstance(event.payload, HealthReportRequested):
            from .health_report import answer_health_request

            answer_health_request(conn, event, datetime.now(UTC))
            return
        if isinstance(event.payload, OwnerSearchSettingsChanged):
            from .search_settings import store_search_settings

            return store_search_settings(conn, event.payload, self.owner_id)
        if isinstance(event.payload, OwnerPreferenceChanged):
            if event.payload.preference.domain != "matching":
                return
            from .owner_preferences import apply_matching_preference
            from types import SimpleNamespace

            return apply_matching_preference(
                conn,
                event.payload,
                SimpleNamespace(owner_id=self.owner_id, profiles=self.profiles, codex=self.codex),
                event.occurred_at,
            )
        if isinstance(event.payload, VacancyFeedback):
            from .feedback_learning import accept_feedback
            from types import SimpleNamespace

            # The runtime passes its reviewed owner explicitly; legacy construction
            # remains useful for non-feedback synthetic publication processors.
            if not self.owner_id:
                raise ValueError("feedback_owner_configuration_required")
            return accept_feedback(
                conn, event.payload, SimpleNamespace(owner_id=self.owner_id), event.occurred_at
            )
        if isinstance(event.payload, MatchFeedback):
            return

        if self.codex and self.codex.enabled:
            from .semantic_repository import _lock

            _lock(conn)

        if isinstance(event.payload, ApiVacancyContent):
            if self.codex and self.codex.enabled:
                accept_content(conn, event.payload, self.profiles, self.codex, event.occurred_at)
            return
        from job_watcher.contracts.content import DescriptionResult, VacancyContent

        if isinstance(event.payload, VacancyContent):
            # General bodies are replicated to the writer. Matcher installation
            # is fenced by the originating post or exact description result.
            return
        if isinstance(event.payload, DescriptionResult):
            if self.content.enabled:
                from .opportunities import process_result

                for ident in process_result(
                    conn,
                    event.payload,
                    self.content,
                    event.occurred_at,
                    exclude_removed=self.admission.exclude_unavailable,
                ):
                    self.process_current(
                        conn,
                        ident,
                        event.occurred_at,
                        notify=event.payload.content.notify if event.payload.content else False,
                        refresh_policy=False,
                    )
            return
        if not isinstance(event.payload, (PublicationPayload, PublicationV2)):
            raise ValueError("live matcher requires a publication")
        if any(p.enabled and not p.reviewed for p in self.profiles):
            raise ValueError("active live profiles require owner review")
        register_profiles(conn, self.profiles)
        capture_receipt(conn, event)
        if self.content.enabled and isinstance(event.payload, PublicationV2):
            from .opportunities import prepare_opportunities
            from types import SimpleNamespace

            batch = prepare_opportunities(conn, event.payload, self.content, event.occurred_at)
            affected = set(batch.affected)
            for pub, ident, version, pubs, repeated in batch.items:
                capture_receipt(conn, SimpleNamespace(payload=pub, event_id=event.event_id))
                associate_receipts(conn, pub, ident)
                self.process_current(
                    conn, ident, event.occurred_at, notify=True, refresh_policy=not repeated
                )
                affected.discard(ident)
            for ident in affected:
                self.process_current(
                    conn, ident, event.occurred_at, notify=False, refresh_policy=False
                )
            return
        observed = observe(conn, event.payload)
        if observed is not None:
            vacancy_id, version, publications = observed
            associate_receipts(conn, event.payload, vacancy_id)
            from .admission_repository import prepare_publications

            # Event time, as on the content path: one clock for admission and work.
            publications = prepare_publications(
                conn, vacancy_id, publications, self.admission, self.profiles, event.occurred_at
            )
            if not publications:
                return
            if self.codex and self.codex.enabled:
                enqueue_vacancy(
                    conn,
                    vacancy_id,
                    self.profiles,
                    self.codex,
                    event.occurred_at,
                    notify=isinstance(event.payload, PublicationV2),
                )
                return
            save_live_evaluation(
                conn,
                vacancy_id,
                version,
                publications,
                self.profiles,
                self.aliases,
                event.correlation_id,
                notify=isinstance(event.payload, PublicationV2),
                scored=self.scored,
            )

    def process_current(self, conn, vacancy_id, now, *, notify=False, refresh_policy=False):
        from .admission_repository import prepare_publications
        from .opportunities import ensure_content
        from .semantic_repository import enqueue_vacancy

        publications = prepare_publications(
            conn,
            vacancy_id,
            current_observations(conn, vacancy_id),
            self.admission,
            self.profiles,
            now,
        )
        if not publications:
            return
        ensure_content(conn, vacancy_id, publications, self.content, now, notify=notify)
        if self.codex and self.codex.enabled:
            enqueue_vacancy(
                conn,
                vacancy_id,
                self.profiles,
                self.codex,
                now,
                notify=notify,
                refresh_policy=refresh_policy,
                content=self.content,
            )
        else:
            version = conn.execute(
                "SELECT current_version FROM vacancies WHERE vacancy_id=%s", (vacancy_id,)
            ).fetchone()[0]
            save_live_evaluation(
                conn,
                vacancy_id,
                version,
                publications,
                self.profiles,
                self.aliases,
                uuid4(),
                notify=notify,
                scored=self.scored,
            )


@dataclass(frozen=True)
class RecheckPage:
    count: int
    next_cursor: object
    complete: bool


def recheck_profile(
    conn,
    profiles,
    profile_id,
    limit,
    after,
    notify=False,
    aliases=None,
    *,
    scored=False,
    codex=None,
    content=None,
):
    """Keep all current profiles in the snapshot when explicitly rechecking one."""
    if (
        type(limit) is not int
        or not 1 <= limit <= 10000
        or not any(p.id == profile_id for p in profiles)
    ):
        raise ValueError("invalid recheck profile or page limit")
    if codex and codex.enabled:
        from .semantic_repository import _lock

        _lock(conn)
    register_profiles(conn, profiles)
    rows = conn.execute(
        """SELECT vacancy_id FROM vacancies WHERE (%s::uuid IS NULL OR vacancy_id>%s)
        ORDER BY vacancy_id LIMIT %s""",
        (after, after, limit),
    ).fetchall()
    count = 0
    aliases = effective_aliases(profiles, aliases)
    for (vacancy_id,) in rows:
        seed_receipts(conn, vacancy_id)
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(vacancy_id),))
        version = conn.execute(
            "SELECT current_version FROM vacancies WHERE vacancy_id=%s", (vacancy_id,)
        ).fetchone()[0]
        if codex and codex.enabled:
            from .semantic_repository import enqueue_vacancy

            enqueue_vacancy(
                conn, vacancy_id, profiles, codex, datetime.now(UTC), notify=notify, content=content
            )
            count += 1
            continue
        publications = current_observations(conn, vacancy_id)
        count += save_live_evaluation(
            conn,
            vacancy_id,
            version,
            publications,
            profiles,
            aliases,
            uuid4(),
            notify=notify,
            scored=scored,
        )
    return RecheckPage(count, rows[-1][0] if rows else after, len(rows) < limit)
