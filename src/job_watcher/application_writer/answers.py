"""Owner-confirmed chat answers and instructions augment one immutable generation snapshot."""

from hashlib import sha256
import json
import re
from .experience import CandidateFact
from .experience_layout import stored_scope
from .latex_intake import scan_latex, plain_latex


def _employer_names(company):
    # Plain text keeps styling residue ("blue(Rant Studios)"); a parenthesised name is the
    # employer, and its part before a comma ("Example Studio, a Sample Company") is how owners say it.
    names = re.findall(r"\(([^()]+)\)", company) or [company]
    names += [name.split(",", 1)[0] for name in names]
    return {name.strip() for name in names if len(name.strip()) >= 3}


def _scope(text, template):
    text = text.casefold()
    candidates = []
    for span in scan_latex(template.source):
        if span.command != "customcventry" or len(span.arguments) != 6:
            continue
        company = plain_latex(template.source[slice(*span.arguments[1])]).strip()
        dates = plain_latex(template.source[slice(*span.arguments[0])]).strip()
        scope = stored_scope(template, span)
        if scope is None:
            continue
        if any(
            re.search(r"(?<!\w)" + re.escape(name.casefold()) + r"(?!\w)", text)
            for name in _employer_names(company)
        ):
            candidates.append((scope, dates))
    if len(candidates) == 1:
        return candidates[0][0]
    precise = [scope for scope, dates in candidates if dates and dates.casefold() in text]
    return precise[0] if len(precise) == 1 else None


def incorporate_answers(experience, template, request):
    answers = getattr(request, "owner_answers", [])
    if not answers:
        return experience
    facts = list(experience.facts)
    by_id = {f.fact_id: f for f in facts}
    for answer in answers:
        ident = "answer-" + answer.answer_id.hex
        scope = _scope("\n".join([*answer.questions, answer.text]), template)
        fact = CandidateFact(
            fact_id=ident,
            status="confirmed",
            kind="experience" if scope else "qualification",
            language="ru" if re.search("[А-Яа-яЁё]", answer.text) else "en",
            scope_id=scope,
            sources=[
                "owner-answer:" + answer.answer_id.hex,
                "question-job:" + str(answer.question_job_id),
            ],
            text=answer.text,
        )
        if ident in by_id:
            if by_id[ident].model_dump() != fact.model_dump():
                raise ValueError("owner_answer_identity_conflict")
        else:
            facts.append(fact)
            by_id[ident] = fact
    return _rehash(experience, facts)


def incorporate_instructions(experience, template, request):
    """The owner is the candidate: qualifications they ask to add are their own claims.

    The fact lives in the input snapshot, so later revisions inherit it through the parent.
    """
    text = (getattr(request, "instructions", "") or "").strip()
    if not text:
        return experience
    ident = "instruction-" + request.job_id.hex
    if any(f.fact_id == ident for f in experience.facts):
        return experience
    scope = _scope(text, template)
    fact = CandidateFact(
        fact_id=ident,
        status="confirmed",
        kind="experience" if scope else "qualification",
        language="ru" if re.search("[А-Яа-яЁё]", text) else "en",
        scope_id=scope,
        sources=["owner-instruction:" + request.job_id.hex],
        text=text,
    )
    return _rehash(experience, [*experience.facts, fact])


def _rehash(experience, facts):
    digest = sha256(
        json.dumps(
            [f.model_dump(mode="json") for f in facts], ensure_ascii=False, sort_keys=True
        ).encode()
    ).hexdigest()
    return experience.model_copy(update={"facts": facts, "sha256": digest})
