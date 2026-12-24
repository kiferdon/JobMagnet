"""A deterministic editable Markdown inventory; imports are drafts, never facts."""

from hashlib import sha256
from pathlib import Path
import re
from typing import Annotated, Literal

from pydantic import Field

from job_watcher.contracts.base import WireModel


_TEMPLATE_ID = r"^[a-z0-9][a-z0-9_-]{0,63}$"


class CandidateFact(WireModel):
    fact_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,99}$")
    status: Literal["confirmed", "needs_confirmation", "excluded"]
    kind: Literal["experience", "project", "skill", "qualification", "achievement"]
    language: Literal["en", "ru"]
    scope_id: str | None = Field(default=None, pattern=r"^[a-z0-9:_-]{1,100}$")
    # Template IDs that may use this fact; None means every template.
    templates: list[Annotated[str, Field(pattern=_TEMPLATE_ID)]] | None = Field(
        default=None, min_length=1, max_length=50
    )
    sources: list[str] = Field(min_length=1, max_length=20)
    text: str = Field(min_length=1, max_length=12000, repr=False)


class ExperienceSnapshot(WireModel):
    sha256: str
    facts: list[CandidateFact] = Field(max_length=2000, repr=False)

    @property
    def confirmed_facts(self):
        return [fact for fact in self.facts if fact.status == "confirmed"]

    def facts_for(self, template_id):
        """Confirmed facts the template may use: unrestricted ones and those naming it."""
        return [
            fact
            for fact in self.confirmed_facts
            if fact.templates is None or template_id in fact.templates
        ]


def parse_experience(raw: bytes) -> ExperienceSnapshot:
    try:
        if len(raw) > 1048576:
            raise ValueError("inventory exceeds size limit")
        text = raw.decode("utf-8")
        header, *blocks = re.split(r"(?m)^## ", text)
        if header.strip() != "# Candidate experience\nInventory-Version: 1" or len(blocks) > 2000:
            raise ValueError("invalid inventory header or fact count")
        facts, ids = [], set()
        for block in blocks:
            lines = block.splitlines()
            ident = lines.pop(0).strip()
            metadata, sources = {}, []
            while lines and lines[0] != "Text:":
                line = lines.pop(0)
                key, sep, value = line.partition(": ")
                if not sep or key not in {
                    "Status",
                    "Kind",
                    "Language",
                    "Source",
                    "Scope",
                    "Templates",
                }:
                    raise ValueError("invalid inventory metadata")
                if key == "Source":
                    if not value.strip() or len(value) > 500:
                        raise ValueError("invalid inventory source")
                    sources.append(value)
                elif key in metadata:
                    raise ValueError("duplicate inventory metadata")
                else:
                    metadata[key] = value
            if not lines or not {"Status", "Kind", "Language"} <= set(metadata) or ident in ids:
                raise ValueError("missing or duplicate inventory fields")
            facts.append(
                CandidateFact(
                    fact_id=ident,
                    status=metadata["Status"],
                    kind=metadata["Kind"],
                    language=metadata["Language"],
                    sources=sources,
                    scope_id=metadata.get("Scope"),
                    templates=_templates(metadata.get("Templates")),
                    text="\n".join(lines[1:]).strip(),
                )
            )
            ids.add(ident)
        return ExperienceSnapshot(sha256=sha256(raw).hexdigest(), facts=facts)
    except (UnicodeError, ValueError, IndexError):
        raise ValueError("invalid candidate experience inventory") from None


def _templates(value):
    if value is None:
        return None
    names = [name.strip() for name in value.split(",")]
    if not all(names) or len(set(names)) != len(names):
        raise ValueError("invalid inventory templates")
    return names


def load_experience(path: Path) -> ExperienceSnapshot:
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError("experience inventory requires a private regular file")
    with path.open("rb") as stream:
        return parse_experience(stream.read(1048577))


def draft_experience(facts: list[CandidateFact]) -> str:
    parts = ["# Candidate experience\nInventory-Version: 1\n"]
    for fact in facts:
        if "\n## " in fact.text:
            raise ValueError("fact text must not introduce inventory headings")
        parts.append(
            f"## {fact.fact_id}\nStatus: needs_confirmation\nKind: {fact.kind}\n"
            f"Language: {fact.language}\n"
            + (f"Scope: {fact.scope_id}\n" if fact.scope_id else "")
            + (f"Templates: {', '.join(fact.templates)}\n" if fact.templates else "")
            + "".join(f"Source: {source}\n" for source in fact.sources)
            + "Text:\n"
            + fact.text
            + "\n"
        )
    result = "\n".join(parts)
    parse_experience(result.encode())
    return result
