"""Synthetic example of changing an eligibility rule at fixed score thresholds."""

from scripts.evaluate_matching import _decision


def require_known_eligibility(case, snapshot, thresholds):
    baseline = _decision(case, snapshot, thresholds)
    eligible = [result for result in case.results if result.eligibility != "unknown"]
    candidate = _decision(case.model_copy(update={"results": eligible}), snapshot, thresholds)
    if baseline.visible and not candidate.visible:
        return baseline.model_copy(
            update={"visible": False, "route": "rejected", "reason": "eligibility_not_confirmed"}
        )
    return candidate if eligible else baseline
