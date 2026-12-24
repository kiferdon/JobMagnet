"""Deterministic admission, never a professional-fit or eligibility assessment."""

from hashlib import sha256
import json
import re
from typing import Literal

from pydantic import Field

from job_watcher.contracts.base import WireModel

ADMISSION_VERSION = "admission-v1"
JOB_CUES = re.compile(
    r"https?://|c\+\+|unreal|ue[45]|вакан|разработ|программист|инженер|"
    r"нанима|ищем|требует|отклик|зарплат|релока|hiring|vacanc|job|developer|"
    r"engineer|programmer|apply|salary|relocat|opportunit|position|recruit|resume|резюме",
    re.IGNORECASE,
)


class AdmissionResult(WireModel):
    state: Literal["admitted", "locally_filtered"]
    reason: str
    template_hits: list[str] = Field(default_factory=list)


def admit_publication(publication, settings):
    passed = AdmissionResult(state="admitted", reason="uncertain_or_possible_job")
    if not settings.enabled:
        return passed.model_copy(update={"reason": "filter_disabled"})
    text = publication.text.strip()
    links = getattr(publication, "candidate_urls", []) or []
    if links or getattr(publication, "application_url", None):
        return passed
    if not text:
        return AdmissionResult(state="locally_filtered", reason="empty_without_links")
    if len(text) > settings.max_template_characters:
        return passed.model_copy(update={"reason": "template_input_limit"})
    hits = []
    try:
        for template in settings.templates:
            if template.source_ids and publication.source_id not in template.source_ids:
                continue
            if template._compiled.fullmatch(text):
                hits.append(template.id)
        if not JOB_CUES.search(text):
            active = next((t.id for t in settings.templates if t.active and t.id in hits), None)
            if active:
                return AdmissionResult(
                    state="locally_filtered",
                    reason="administrative_template:" + active,
                    template_hits=hits,
                )
    except (ValueError, TypeError, re.error):
        return passed.model_copy(update={"reason": "admission_error"})
    return passed.model_copy(update={"template_hits": hits})


def admission_fingerprint(settings, profiles):
    return sha256(
        json.dumps(
            {
                "version": ADMISSION_VERSION,
                "settings": settings.model_dump(mode="json"),
                "profiles": [p.model_dump(mode="json") for p in profiles if p.enabled],
            },
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
