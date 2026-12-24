"""Matcher-owned identities, immutable profiles, and observation history."""

import json
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from psycopg.types.json import Jsonb

from job_watcher.contracts.publications import PublicationPayload
from job_watcher.contracts.live import PublicationV2
from job_watcher.domain.identity import canonical_key


def profile_fingerprint(profile):
    return sha256(
        json.dumps(profile.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def assert_profile_unchanged(stored_fingerprint, profile):
    if stored_fingerprint != profile_fingerprint(profile):
        raise ValueError("profile version reused with changed configuration")


def register_profiles(conn, profiles):
    for profile in sorted(profiles, key=lambda value: (value.id, value.version)):
        conn.execute(
            """INSERT INTO profile_versions VALUES (%s,%s,%s,%s)
            ON CONFLICT (profile_id,profile_version) DO NOTHING""",
            (
                profile.id,
                profile.version,
                profile_fingerprint(profile),
                Jsonb(profile.model_dump(mode="json")),
            ),
        )
        stored = conn.execute(
            "SELECT fingerprint FROM profile_versions WHERE profile_id=%s AND profile_version=%s",
            (profile.id, profile.version),
        ).fetchone()[0]
        assert_profile_unchanged(stored, profile)


def observe(conn, publication, *, identity_key=None):
    source_key = (publication.source_id, publication.external_id)
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        (json.dumps(["source", *source_key]),),
    )
    existing = conn.execute(
        """SELECT content_hash, vacancy_id FROM observations
        WHERE source_id=%s AND external_id=%s AND source_revision=%s""",
        (*source_key, publication.source_revision),
    ).fetchone()
    if existing:
        if existing[0] != publication.content_hash:
            raise ValueError("conflicting observation revision")
        return None
    # A source publication keeps its assigned identity when its application URL changes.
    associated = conn.execute(
        """SELECT o.vacancy_id FROM observation_heads h JOIN observations o
        USING (source_id,external_id,source_revision) WHERE h.source_id=%s AND h.external_id=%s""",
        source_key,
    ).fetchone()
    key = identity_key or canonical_key(publication)
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("identity:" + key,))
    alias = conn.execute(
        "SELECT vacancy_id FROM vacancy_identity_aliases WHERE canonical_key=%s", (key,)
    ).fetchone()
    vacancy_id = associated[0] if associated else (alias[0] if alias else uuid5(NAMESPACE_URL, key))
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(vacancy_id),))
    conn.execute(
        "INSERT INTO vacancies (vacancy_id,canonical_key) VALUES (%s,%s) ON CONFLICT DO NOTHING",
        (vacancy_id, key),
    )
    conn.execute(
        "INSERT INTO vacancy_identity_aliases VALUES(%s,%s) ON CONFLICT DO NOTHING",
        (key, vacancy_id),
    )
    conn.execute(
        """INSERT INTO observations
        (source_id,external_id,source_revision,vacancy_id,content_hash,payload,payload_schema_version)
        VALUES (%s,%s,%s,%s,%s,%s,%s)""",
        (
            *source_key,
            publication.source_revision,
            vacancy_id,
            publication.content_hash,
            Jsonb(publication.model_dump(mode="json")),
            2 if isinstance(publication, PublicationV2) else 1,
        ),
    )
    head = conn.execute(
        "SELECT source_revision FROM observation_heads WHERE source_id=%s AND external_id=%s",
        source_key,
    ).fetchone()
    if head and head[0] >= publication.source_revision:
        return None
    conn.execute(
        """INSERT INTO observation_heads VALUES (%s,%s,%s)
        ON CONFLICT (source_id,external_id) DO UPDATE SET source_revision=EXCLUDED.source_revision""",
        (*source_key, publication.source_revision),
    )
    publications = current_observations(conn, vacancy_id)
    version = conn.execute(
        "SELECT current_version FROM vacancies WHERE vacancy_id=%s", (vacancy_id,)
    ).fetchone()[0]
    return vacancy_id, version, publications


def parse_observation(payload, version):
    model = {1: PublicationPayload, 2: PublicationV2}.get(version)
    if model is None:
        raise ValueError("unsupported retained publication schema")
    return model.model_validate_json(json.dumps(payload))


def current_observations(conn, vacancy_id):
    rows = conn.execute(
        """SELECT o.payload,o.payload_schema_version FROM observation_heads h JOIN observations o
        USING (source_id,external_id,source_revision)
        LEFT JOIN opportunity_links l USING(source_id,external_id)
        WHERE o.vacancy_id=%s AND (l.active IS NULL OR l.active)
        AND NOT COALESCE(l.discovery_container,false)
        AND NOT EXISTS(SELECT 1 FROM source_post_heads p
        WHERE p.source_id=o.source_id AND p.external_id=o.external_id AND p.container)
        ORDER BY o.source_id,o.external_id""",
        (vacancy_id,),
    ).fetchall()
    return [parse_observation(payload, version) for payload, version in rows]


def persist_evaluation(conn, evaluation):
    conn.execute(
        "INSERT INTO vacancy_versions VALUES (%s,%s,%s,%s,%s)",
        (
            evaluation.vacancy_id,
            evaluation.vacancy_version,
            Jsonb(evaluation.facts.model_dump(mode="json")),
            Jsonb(evaluation.provenance),
            evaluation.application_url,
        ),
    )
    for result in evaluation.profile_results:
        conn.execute(
            "INSERT INTO results VALUES (%s,%s,%s,%s,%s,%s)",
            (
                evaluation.vacancy_id,
                evaluation.vacancy_version,
                result.profile_id,
                result.profile_version,
                result.evaluator_version,
                Jsonb(result.model_dump(mode="json")),
            ),
        )
    conn.execute(
        "UPDATE vacancies SET current_version=%s, updated_at=clock_timestamp() WHERE vacancy_id=%s",
        (evaluation.vacancy_version, evaluation.vacancy_id),
    )
