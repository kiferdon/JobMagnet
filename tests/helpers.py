"""Synthetic boundary fixtures; contains no account or CV data."""

from copy import deepcopy


def recent_post_times(case, changes):
    """Post times just before the wall clock, for events stamped with the real clock.

    One value per test, so a republished fixture stays identical. Explicit
    published_at/discovered_at values in changes win.
    """
    from datetime import UTC, datetime, timedelta

    if not hasattr(case, "_recent_post_time"):
        case._recent_post_time = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    posted = case._recent_post_time
    return {
        "published_at": posted.isoformat(),
        "discovered_at": (posted + timedelta(seconds=1)).isoformat(),
        **changes,
    }


def publication_data(**overrides):
    value = {
        "source_id": "sample-channel",
        "external_id": "post-1",
        "source_revision": 1,
        "source_url": "https://careers.example.test/jobs/42",
        "text": "Synthetic remote C++ engineering role",
        "facts": {
            "role": "Software Engineer",
            "company": "Example",
            "skills": ["C++"],
            "work_arrangement": "remote",
            "hiring_countries": ["GB"],
        },
        "published_at": "2026-10-20T08:00:00Z",
        "discovered_at": "2026-10-20T08:01:00Z",
        "ats_namespace": "example/jobs",
        "employer_job_id": "42",
    }
    value.update(deepcopy(overrides))
    return value


def profile_data(**overrides):
    value = {
        "id": "remote-cpp",
        "name": "Remote C++",
        "version": 1,
        "enabled": True,
        "required": [
            {"field": "skills", "operator": "all_of", "operand": ["C++"]},
            {"field": "work_arrangement", "operator": "equals", "operand": "remote"},
        ],
        "stop_factors": [],
        "preferences": [],
        "unknown_policy": "potential",
        "cv_references": ["synthetic-cv:v1"],
    }
    value.update(deepcopy(overrides))
    return value


def make_publication(**overrides):
    import json
    from job_watcher.contracts.publications import PublicationInput

    return PublicationInput.model_validate_json(json.dumps(publication_data(**overrides)))


def make_profile(**overrides):
    from job_watcher.contracts.matching import Profile

    return Profile.model_validate(profile_data(**overrides))


def config_data(**overrides):
    value = {
        "owner_id": "synthetic-owner",
        "timezone": "Asia/Yekaterinburg",
        "sources": [
            {"id": "sample-channel", "type": "telegram", "enabled": True},
            {"id": "sample-web", "type": "web", "enabled": True},
        ],
        "profiles": [profile_data()],
        "retry": {"max_attempts": 5, "delays_seconds": [1, 5, 30, 120]},
    }
    value.update(deepcopy(overrides))
    return value
