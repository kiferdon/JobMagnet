"""Confirmed weighted fit and independent evidence coverage, never a probability."""

from decimal import Decimal, ROUND_HALF_UP

from job_watcher.contracts.scored import CriterionScore, ScoredMatchResult
from .evaluation_live import criterion_truth, evaluate_live, normalized

SCORING_VERSION = "rules-v3"
ZERO = Decimal("0")
ONE = Decimal("1")


def evaluate_scored(facts, profile):
    decision = evaluate_live(facts, profile)
    total, earned, known = ZERO, ZERO, ZERO
    breakdown = []
    for kind, rules in (("required", profile.required), ("preference", profile.preferences)):
        for rule in rules:
            truth = criterion_truth(facts, rule)
            exempt = (
                truth is None
                and rule.field == "compensation"
                and rule.when_unknown == "allow_absent"
                and facts.compensation is None
            )
            fraction = ONE if truth else ZERO
            if rule.field == "skills" and facts.skills is not None:
                wanted = {normalized(value) for value in rule.operand}
                actual = {normalized(value) for value in facts.skills}
                fraction = Decimal(len(wanted & actual)) / Decimal(len(wanted))
            outcome = (
                "exempt"
                if exempt
                else ("unknown" if truth is None else ("matched" if truth else "mismatched"))
            )
            breakdown.append(
                CriterionScore(
                    field=rule.field, kind=kind, outcome=outcome, weight=rule.weight, match=fraction
                )
            )
            if exempt:
                continue
            total += rule.weight
            earned += rule.weight * fraction
            if truth is not None:
                known += rule.weight

    def ratio(value):
        return (value / total if total else ZERO).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    data = decision.model_dump()
    data.update(
        evaluator_version=SCORING_VERSION,
        score=ratio(earned),
        coverage=ratio(known),
        score_state="scored" if known else "insufficient",
        breakdown=breakdown,
    )
    return ScoredMatchResult(**data)
