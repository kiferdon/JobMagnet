"""Owner-declared eligibility policies; never infer held permits from location."""

import re


def eligibility_truth(facts, policy):
    countries = set(facts.hiring_countries or [])
    if not countries:
        return None, None
    requirements = facts.work_authorization
    if requirements is None and "work_authorization" in facts.evidence:
        # An explicit unsupported/conflicting condition is not an absent one.
        return None, None
    if requirements is not None:
        required = {value.strip().casefold() for value in requirements}
        held = {value.strip().casefold() for value in policy.held_authorizations}
        if required <= held:
            return True, "explicit authorization requirements satisfied"
        # A local-work-permit assumption cannot establish citizenship, clearance,
        # sponsorship conditions or another country's requirements.
        generic = {
            "local work permit",
            "local work authorization",
            "right to work",
            "local right to work",
        }
        scoped = []
        for requirement in requirements:
            match = re.fullmatch(r"work_permit:([A-Z]{2})", requirement)
            if match:
                scoped.append(match[1])
            elif requirement.strip().casefold() not in generic:
                return None, None
        if scoped and not set(scoped) <= countries:
            return None, None
    else:
        scoped = []
    assumed = set(policy.assumed_authorization_countries)
    # Without a scoped requirement, multiple hiring jurisdictions do not tell us
    # which local permit the employer demands. All must support the assumption.
    applicable = set(scoped) if scoped else countries
    if applicable and applicable <= assumed:
        return True, "local work authorization assumed obtainable (owner policy)"
    if (
        requirements is None
        and policy.contractor_countries
        and facts.work_arrangement == "remote"
        and "contractor" in (facts.employment_types or [])
    ):
        if "*" in countries or countries & set(policy.contractor_countries):
            return True, "compatible with a declared cross-border contracting route"
    return None, None
