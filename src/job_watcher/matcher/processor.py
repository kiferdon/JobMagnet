"""Canonical rule evaluation inside a job's business transaction."""

from datetime import UTC, datetime
from uuid import uuid4

from job_watcher.contracts.events import EventEnvelope
from job_watcher.contracts.matching import EvaluationPayload
from job_watcher.contracts.publications import PublicationPayload
from job_watcher.contracts.publications import PublicationInput, Facts, Compensation
from job_watcher.contracts.live import PublicationV2
from job_watcher.domain.aggregation import aggregate_facts
from job_watcher.domain.evaluation import evaluate_profiles
from job_watcher.infrastructure.outbox import enqueue_event

from .repository import observe, persist_evaluation, register_profiles


def build_evaluation(vacancy_id, version, publications, profiles):
    if any(isinstance(pub, PublicationV2) for pub in publications):
        # The local mode's old profile vocabulary cannot express newer fields.
        # Project only proven legacy facts, keeping uncertain salary ranges unknown.
        from .live_processor import facts_from_observation, application_link

        projected = []
        for pub in publications:
            if not isinstance(pub, PublicationV2):
                projected.append(pub)
                continue
            live = facts_from_observation(pub, {})
            fields = {name: getattr(live, name) for name in Facts.model_fields}
            pay = live.compensation
            fields["compensation"] = (
                Compensation(
                    amount=pay.minimum, currency=pay.currency, period=pay.period, basis=pay.basis
                )
                if pay and pay.minimum is not None and pay.minimum == pay.maximum and pay.basis
                else None
            )
            projected.append(
                PublicationInput(
                    source_id=pub.source_id,
                    external_id=pub.external_id,
                    source_revision=pub.source_revision,
                    source_url=application_link(pub),
                    text=pub.text,
                    facts=Facts(**fields),
                    published_at=pub.published_at,
                    discovered_at=pub.discovered_at,
                )
            )
        publications = projected
    aggregate = aggregate_facts(publications)
    urls = sorted({pub.source_url for pub in publications if pub.source_url})
    return EvaluationPayload(
        vacancy_id=vacancy_id,
        vacancy_version=version,
        facts=aggregate.facts,
        application_url=urls[0] if urls else None,
        provenance=aggregate.provenance,
        profile_results=evaluate_profiles(aggregate.facts, profiles),
    )


class MatcherProcessor:
    def __init__(self, profiles):
        self.profiles = tuple(profiles)

    def handle(self, conn, event):
        if not isinstance(event.payload, PublicationPayload):
            raise ValueError("matcher requires a publication")
        register_profiles(conn, self.profiles)
        observed = observe(conn, event.payload)
        if observed is None:
            return
        vacancy_id, version, publications = observed
        evaluation = build_evaluation(vacancy_id, version + 1, publications, self.profiles)
        if version:
            previous = conn.execute(
                "SELECT facts FROM vacancy_versions WHERE vacancy_id=%s AND vacancy_version=%s",
                (vacancy_id, version),
            ).fetchone()[0]
            if previous == evaluation.facts.model_dump(mode="json"):
                return
        persist_evaluation(conn, evaluation)
        enqueue_event(
            conn,
            "vacancy.evaluated",
            EventEnvelope(
                event_id=uuid4(),
                schema_version=1,
                occurred_at=datetime.now(UTC),
                correlation_id=event.correlation_id,
                payload=evaluation,
            ),
        )
