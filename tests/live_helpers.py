"""Synthetic live-boundary fixtures, independent of private configuration."""

from copy import deepcopy


def live_profile_data(**changes):
    value = {
        "id": "synthetic-cpp",
        "name": "Synthetic systems",
        "version": 1,
        "required": [{"field": "skills", "operator": "all_of", "operand": ["C++"]}],
        "declared_fields": ["skills"],
        "reviewed": True,
    }
    value.update(deepcopy(changes))
    return value


def live_config_data(**changes):
    value = {
        "mode": "live",
        "notification_bot_id": 987654,
        "owner_user_id": 123456,
        "destination_chat_id": 123456,
        "notifications_enabled": False,
        "reader_enabled": False,
        "quiet_hours": {"start": "23:00", "end": "08:00"},
        "sources": [
            {
                "id": "allowed",
                "type": "telegram",
                "address": "@example",
                "peer_id": -100123,
                "collection_reviewed": True,
            }
        ],
        "profiles": [live_profile_data()],
    }
    value.update(deepcopy(changes))
    return value


def live_publication_data(**changes):
    value = {
        "source_id": "allowed",
        "source_type": "telegram",
        "external_id": "101",
        "source_revision": 1,
        "publication_url": "https://t.me/example/101",
        "application_url": "https://careers.example.test/jobs/42",
        "text": "Role: C++ engineer\nSkills: C++\nWork arrangement: remote",
        "published_at": "2026-10-23T06:00:00Z",
        "discovered_at": "2026-10-23T06:00:01Z",
    }
    value.update(deepcopy(changes))
    return value


def make_live_settings(case, service, **changes):
    import json
    from job_watcher.config_live import LiveConfig

    return case.settings(service).model_copy(
        update={"config": LiveConfig.model_validate_json(json.dumps(live_config_data(**changes)))}
    )


def make_live_evaluation(vacancy_id=None, version=1, **changes):
    import json
    from uuid import uuid4
    from job_watcher.config_live import LiveConfig
    from job_watcher.contracts.live import PublicationV2
    from job_watcher.matcher.live_processor import build_live_evaluation
    from datetime import UTC, datetime

    config = LiveConfig.model_validate_json(json.dumps(live_config_data()))
    pub = PublicationV2.model_validate_json(json.dumps(live_publication_data()))
    value = build_live_evaluation(
        vacancy_id or uuid4(),
        version,
        [pub],
        config.profiles,
        now=datetime(2026, 10, 23, 6, tzinfo=UTC),
    )
    return value.model_copy(update=changes)


def live_evaluation_event(evaluation):
    from uuid import uuid4
    from job_watcher.contracts.events import EventEnvelopeV2

    return EventEnvelopeV2(
        event_id=uuid4(),
        schema_version=2,
        occurred_at=evaluation.evaluated_at,
        correlation_id=uuid4(),
        payload=evaluation,
    )
