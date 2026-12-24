"""Optional local daily allowances; provider quotas remain authoritative."""


def daily_budget_available(requests_used, tokens_used, request_limit, token_budget, reserve=0):
    return (request_limit is None or requests_used < request_limit) and (
        token_budget is None or tokens_used + reserve <= token_budget
    )
