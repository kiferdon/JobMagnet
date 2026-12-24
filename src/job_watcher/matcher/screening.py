"""One inference call: compact screening or independently validated assessments."""

from collections import Counter
from copy import deepcopy
import json
from typing import Literal

from pydantic import Field

from job_watcher.contracts.base import WireModel
from job_watcher.contracts.semantic import CriterionJudgment, ProfileJudgment
from job_watcher.contracts.json_schema import strict_output_schema


class ScreeningResult(WireModel):
    kind: Literal["screened_out"] = "screened_out"
    reason: Literal["not_a_vacancy", "explicitly_unrelated_role"]
    evidence: str = Field(min_length=1, max_length=300)
    profile_ids: list[str] = Field(min_length=1, max_length=100)


def compact_input(items, profiles):
    from .semantic import compact_profiles

    compact = compact_profiles(profiles)
    catalog, by_value = {}, {}
    active = {p.id: p for p in profiles if p.enabled}
    for entry in compact:
        p = active[entry["profile_id"]]
        feedback = [
            [r for r in item.get("feedback_rules", []) if p.id in r["profile_ids"]]
            for item in items
        ]
        refs = []
        for rule in entry["criteria"]:
            value = {k: v for k, v in rule.items() if k != "id"}
            context = [
                value,
                p.unknown_policy,
                p.candidate.sha256 if p.candidate else None,
                feedback,
            ]
            key = json.dumps(context, sort_keys=True, ensure_ascii=False)
            if key not in by_value:
                by_value[key] = "c" + str(len(catalog))
                catalog[by_value[key]] = value
            refs.append({"id": rule["id"], "ref": by_value[key]})
        entry["criteria"] = refs
    snapshots = {
        p.candidate.sha256: p.candidate.model_dump(mode="json")
        for p in active.values()
        if p.candidate
    }
    return {
        "profiles": compact,
        "criterion_catalog": catalog,
        "vacancies": items,
        **({"candidate_snapshots": snapshots} if snapshots else {}),
    }


def build_compact_prompt(items, profiles, *, compact_evidence=False):
    from .semantic import build_legacy_prompt, items_with_location

    items, profiles = items_with_location(items, profiles)
    instructions = build_legacy_prompt([], profiles).rsplit("\n", 1)[0]
    instructions += (
        "\nCombined response v1: each item is either {id,kind:'screened_out',reason:"
        "'not_a_vacancy'|'explicitly_unrelated_role',evidence,profile_ids} or "
        "{id,kind:'evaluated',shared_criteria:[{id,outcome,evidence}],profiles:[...]}. "
        "Screen out only clear non-vacancies or roles explicitly unrelated to EVERY supplied "
        "profile. Cite a short exact excerpt and ALL profile_ids. Missing keywords, salary, "
        "experience, geography or other facts NEVER justify screening out. Incomplete, mixed "
        "or uncertain opportunities require evaluated results for every profile. "
        "criterion_catalog defines criteria once; profiles map local criterion IDs to ref IDs. "
        "Identical refs have identical policy context: return their judgment once in "
        "shared_criteria using the ref ID; omit those judgments from profile criteria. "
        "Other judgments may use local IDs in each profile. Never supply both. "
        "Concern criterion_ids may cite shared refs or that profile's local criterion IDs; "
        "shared refs are expanded within that profile before authority checks. "
        "All original evidence and feedback validation rules still apply. Each profile keeps its own "
        "professional fit, category, concerns and feedback effects. An item with "
        "force_evaluation=true MUST receive a complete evaluated result; screening is bypassed. "
        "Every evaluated item also has display:{role,company}: the advertised job title and "
        "the hiring employer's name, each copied verbatim as one line (at most 120 characters) "
        "from that vacancy's text. Use null when absent, hidden/confidential, only a recruiter, "
        "job board or channel name, or when the text advertises several different jobs. "
        "Display is cosmetic and never affects the assessment. "
        "No tools or browsing.\n"
    )
    data = compact_input(items, profiles)
    if compact_evidence and data.get("candidate_snapshots"):
        # The verified facts and IDs remain complete. Storage provenance is
        # retained in the validated snapshot, where the model cannot alter it.
        fields = ("fact_id", "kind", "text", "language", "scope_id")
        data["candidate_fact_fields"] = fields
        data["candidate_snapshots"] = {
            key: [tuple(fact[field] for field in fields) for fact in snapshot["facts"]]
            for key, snapshot in data["candidate_snapshots"].items()
        }
        for profile in data["profiles"]:
            profile.pop("cv_references", None)
        instructions += (
            "Candidate snapshots contain fact rows in candidate_fact_fields order; "
            "use their fact_id values as usual.\n"
        )
    return instructions + json.dumps(data, ensure_ascii=False, separators=(",", ":"))


DISPLAY_LIMITS = {"role": 120, "company": 120}
_HIDDEN_EMPLOYER = {"hidden", "скрыто", "скрыта", "n/a", "none", "null"}


def display_quotes(raw, text):
    """Keep only exact one-line source quotes; an invalid display is simply dropped."""
    from job_watcher.domain.job_card import _ANONYMOUS

    display = raw.get("display") if isinstance(raw, dict) else None
    if not isinstance(display, dict):
        return {}
    quotes = {}
    for field, limit in DISPLAY_LIMITS.items():
        value = display.get(field)
        if not isinstance(value, str):
            continue
        value = value.strip()
        if not value or len(value) > limit or "\n" in value or value not in text:
            continue
        if field == "company" and (
            _ANONYMOUS.search(value) or value.casefold() in _HIDDEN_EMPLOYER
        ):
            continue
        quotes[field] = value
    return quotes


def validate_combined_results(response, items, profiles, options, details=None, displays=None):
    from .semantic import RejectedResult, rejection_reason, validate_results

    raw_items = response.get("items", []) if isinstance(response, dict) else []
    if not isinstance(raw_items, list):
        raw_items = []
    raw_items = [x for x in raw_items if isinstance(x, dict) and isinstance(x.get("id"), str)]
    counts = Counter(x["id"] for x in raw_items)
    mapped = {x["id"]: x for x in raw_items}
    data = compact_input(items, profiles)
    references = {p["profile_id"]: p["criteria"] for p in data["profiles"]}
    active_ids = set(references)
    good, errors = {}, {}
    for item in items:
        ident = item["id"]
        try:
            if counts[ident] != 1:
                raise ValueError("missing or duplicated response item")
            raw = mapped[ident]
            if raw.get("kind") == "screened_out":
                if item.get("force_evaluation"):
                    raise ValueError("manual evaluation cannot be screened out")
                result = ScreeningResult.model_validate({k: v for k, v in raw.items() if k != "id"})
                if (
                    not result.evidence.strip()
                    or result.evidence not in item["text"]
                    or set(result.profile_ids) != active_ids
                    or len(result.profile_ids) != len(active_ids)
                ):
                    raise ValueError("unverified or incomplete screening evidence")
                good[ident] = result
                continue
            if raw.get("kind") not in {None, "evaluated"}:
                raise ValueError("unsupported combined result kind")
            expanded = deepcopy(raw)
            expanded.pop("kind", None)
            shared = expanded.pop("shared_criteria", [])
            judgments = [CriterionJudgment.model_validate(x) for x in shared]
            by_ref = {x.id: x for x in judgments}
            if len(by_ref) != len(judgments) or not set(by_ref) <= set(data["criterion_catalog"]):
                raise ValueError("unknown or duplicate shared criterion")
            used = set()
            for entry in expanded["profiles"]:
                local = entry["criteria"]
                local_ids = {ref["id"] for ref in references[entry["profile_id"]]}
                shared_ids = {}
                for ref in references[entry["profile_id"]]:
                    if ref["ref"] in by_ref:
                        shared_ids.setdefault(ref["ref"], []).append(ref["id"])
                        if any(x["id"] == ref["id"] for x in local):
                            raise ValueError("duplicate local/shared judgment")
                        used.add(ref["ref"])
                        local.append(
                            by_ref[ref["ref"]]
                            .model_copy(update={"id": ref["id"]})
                            .model_dump(mode="json")
                        )
                for concern in entry.get("concerns", []):
                    normalized = []
                    for criterion_id in concern.get("criterion_ids", []):
                        if criterion_id in local_ids:
                            normalized.append(criterion_id)
                        elif criterion_id in shared_ids:
                            normalized.extend(shared_ids[criterion_id])
                        else:
                            raise ValueError("unknown or cross-profile concern criterion")
                    concern["criterion_ids"] = list(dict.fromkeys(normalized))
            if used != set(by_ref):
                raise ValueError("unused shared judgment")
            inner = {}
            valid, invalid = validate_results(
                {"items": [expanded]}, [item], profiles, options, inner
            )
            if invalid:
                raise RejectedResult(inner.get(ident, "invalid_expanded_assessment"))
            good[ident] = valid[ident]
            if displays is not None and (quotes := display_quotes(raw, item["text"])):
                displays[ident] = quotes
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            errors[ident] = "codex_invalid_result"
            if details is not None:
                details[ident] = rejection_reason(error)
    return good, errors


def batch_criterion_refs(items, profiles):
    """The criterion catalog refs of one batch prompt, as build_compact_prompt makes it."""
    from .semantic import items_with_location

    items, profiles = items_with_location(items, profiles)
    return sorted(compact_input(items, profiles)["criterion_catalog"])


def combined_output_schema(item_ids=(), profile_ids=(), criterion_refs=()):
    """The combined response schema, pinned to one batch's exact shape when given.

    With item and profile IDs, the schema itself requires every batch item once and,
    for an evaluated item, every active profile once. With the batch's criterion refs,
    an evaluated item judges every catalog criterion once in shared_criteria (refs are
    already unique per policy context, so local judgments are not needed). This is the
    same coverage the validator demands. Without these bounds the model answered a
    clearly unrelated post as `evaluated` with no profiles, or with every profile
    rejected and no criterion judged, instead of screening it out with a quote."""
    profile = ProfileJudgment.model_json_schema()
    definitions = profile.pop("$defs", {})
    screening = ScreeningResult.model_json_schema()
    screening["properties"]["id"] = {"type": "string"}
    item_id = {"type": "string", **({"enum": list(item_ids)} if item_ids else {})}
    profile_list = {"type": "array", "items": profile}
    shared = {"type": "array", "maxItems": 300, "items": CriterionJudgment.model_json_schema()}
    if criterion_refs:
        shared.update(minItems=len(criterion_refs), maxItems=len(criterion_refs))
        shared["items"]["properties"]["id"] = {"type": "string", "enum": list(criterion_refs)}
        profile["properties"]["criteria"]["maxItems"] = 0
    if item_ids:
        screening["properties"]["id"] = dict(item_id)
    if profile_ids:
        exact = {"minItems": len(profile_ids), "maxItems": len(profile_ids)}
        profile["properties"]["profile_id"] = {"type": "string", "enum": list(profile_ids)}
        profile_list.update(exact)
        screening["properties"]["profile_ids"] = {
            "type": "array",
            "items": {"type": "string", "enum": list(profile_ids)},
            **exact,
        }
    evaluated = {
        "type": "object",
        "properties": {
            "id": item_id,
            "kind": {"type": "string", "enum": ["evaluated"]},
            "shared_criteria": shared,
            "profiles": profile_list,
            "display": {
                "type": "object",
                "properties": {
                    field: {"anyOf": [{"type": "string", "maxLength": limit}, {"type": "null"}]}
                    for field, limit in DISPLAY_LIMITS.items()
                },
            },
        },
    }
    return strict_output_schema(
        {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    **(
                        {"minItems": len(item_ids), "maxItems": len(item_ids)}
                        if item_ids
                        else {"maxItems": 5}
                    ),
                    "items": {"anyOf": [screening, evaluated]},
                }
            },
            "$defs": definitions,
        }
    )
