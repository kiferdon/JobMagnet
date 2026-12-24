"""Owner phrasebook: language-dependent fixed resume text shared by all family templates.

Preambles are trusted owner LaTeX, like a template bundle. Phrases are plain text.
"""

from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Literal

from pydantic import Field, model_validator

from job_watcher.contracts.base import WireModel

Language = Literal["en", "ru"]
# Phrases are escaped on use, so only command and group syntax is rejected.
_LATEX = re.compile(r"[\\{}]")


class LanguageSettings(WireModel):
    compiler: Literal["pdflatex", "xelatex", "lualatex"]
    preamble: str = Field(min_length=1, max_length=8192, repr=False)


class Phrase(WireModel):
    """Equivalent fixed text per language. `header` phrases apply only before the first
    section, for example a current location that differs from an employer's city."""

    en: str | None = None
    ru: str | None = None
    scope: Literal["anywhere", "header"] = "anywhere"

    def text(self, language):
        return getattr(self, language)


class Phrasebook(WireModel):
    phrasebook_version: Literal[1]
    languages: dict[Language, LanguageSettings] = Field(min_length=2)
    phrases: list[Phrase] = Field(max_length=500, repr=False)
    keep: list[str] = Field(default_factory=list, max_length=500, repr=False)

    @model_validator(mode="after")
    def consistent(self):
        languages = set(self.languages)
        seen = set()
        for phrase in self.phrases:
            defined = {language for language in ("en", "ru") if phrase.text(language) is not None}
            if defined != languages:
                raise ValueError("every phrase must define every phrasebook language")
            for language in sorted(defined):
                text = phrase.text(language)
                if text != text.strip() or not 1 <= len(text) <= 300 or "\n" in text:
                    raise ValueError("phrases must be single-line trimmed text")
                if _LATEX.search(text):
                    raise ValueError("phrases must be plain text without LaTeX")
                if (language, phrase.scope, text) in seen:
                    raise ValueError("duplicate phrase text")
                seen.add((language, phrase.scope, text))
        for text in self.keep:
            if text != text.strip() or not 1 <= len(text) <= 300 or "\n" in text:
                raise ValueError("kept terms must be single-line trimmed text")
        return self


class PhrasebookSnapshot(WireModel):
    sha256: str
    phrasebook: Phrasebook = Field(repr=False)


def parse_phrasebook(raw: bytes) -> PhrasebookSnapshot:
    try:
        if len(raw) > 262144:
            raise ValueError("phrasebook exceeds size limit")
        data = json.loads(raw.decode("utf-8"))
        return PhrasebookSnapshot(
            sha256=sha256(raw).hexdigest(), phrasebook=Phrasebook.model_validate(data, strict=False)
        )
    except (UnicodeError, ValueError):
        raise ValueError("invalid resume phrasebook") from None


def load_phrasebook(path: Path) -> PhrasebookSnapshot:
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError("phrasebook requires a private regular file")
    with path.open("rb") as stream:
        return parse_phrasebook(stream.read(262145))
