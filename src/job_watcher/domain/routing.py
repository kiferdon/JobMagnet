"""Eligibility gates and score-based owner decisions, with legacy compatibility."""

from decimal import Decimal


def result_data(result):
    return result if isinstance(result, dict) else result.model_dump(mode="json")


def weighted_results(results, weights=None):
    """Owner profile weights: drop inactive profiles and scale scores of the rest.

    weights maps active profile IDs to a 0-1 weight; None leaves results unchanged.
    A weighted result keeps its stored score as raw_score for display.
    """
    values = [result_data(result) for result in results]
    if weights is None:
        return values
    weighted = []
    for result in values:
        weight = weights.get(result.get("profile_id"))
        if weight is None:
            continue
        weight = Decimal(str(weight))
        if result.get("score") is not None and weight != 1:
            result = {
                **result,
                "raw_score": result["score"],
                "weight": str(weight),
                "score": str((Decimal(str(result["score"])) * weight).quantize(Decimal("0.01"))),
            }
        weighted.append(result)
    return weighted


def _active(approved, weights):
    if approved is None or weights is None:
        return approved
    return {key: value for key, value in approved.items() if key in weights}


def result_route(result, thresholds):
    if result.get("eligibility") == "failed" or result.get("violated"):
        return "rejected"
    score = Decimal(str(result["score"]))
    if result.get("content_quality") in {"post_fallback", "fragment"}:
        # A provisional score from partial content is unreliable, so it gets a
        # lower floor than soft and is never chosen; clear mismatches still drop.
        return "potential" if score >= thresholds.partial else "rejected"
    if score < thresholds.soft:
        return "rejected"
    if result.get("eligibility") == "unknown":
        return "potential"
    return "chosen" if score > thresholds.hard else "potential"


def best_result(results, approved=None, *, thresholds=None, weights=None):
    approved = _active(approved, weights)
    # An assessment by an older version of an active profile stays valid: profile
    # and policy changes apply to new assessments and never hide existing ones.
    candidates = [
        result
        for result in weighted_results(results, weights)
        if approved is None or result_data(result).get("profile_id") in approved
    ]
    candidates = [
        r
        for r in candidates
        if r.get("score") is not None and r.get("score_state", "scored") == "scored"
    ]

    def rank(result):
        route_rank = {"chosen": 0, "potential": 1, "rejected": 2}
        eligibility_rank = {"passed": 0, None: 0, "unknown": 1, "failed": 2}
        return (
            route_rank[result_route(result, thresholds)]
            if thresholds is not None
            else eligibility_rank[result.get("eligibility")],
            -Decimal(str(result["score"])),
            result["profile_id"],
        )

    return min(candidates, key=rank, default=None)


def route_results(results, thresholds, approved=None, weights=None):
    approved = _active(approved, weights)
    values = weighted_results(results, weights)
    if approved is not None:
        # Older profile versions still count; only a vacancy that no active
        # profile has assessed yet is pending.
        values = [r for r in values if r["profile_id"] in approved]
        if approved and not values:
            return "pending"
    if thresholds is None:
        if any(r.get("category") == "strong" for r in values):
            return "chosen"
        return "potential" if any(r.get("category") == "potential" for r in values) else "rejected"
    if weights is not None and not values:
        return "rejected"
    best = best_result(values, approved, thresholds=thresholds)
    if best is None:
        return "pending"
    return result_route(best, thresholds)
