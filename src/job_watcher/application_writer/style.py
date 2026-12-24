"""Deterministic voice and Summary-placement checks for generated CV text.

The CV speaks for the owner: English text is impersonal (implied first person, such
as "Built ...", "Experienced in ...") or first person, never third person ("Uses ...").
Russian text uses the first person ("Разработал", "Владею"). Generic development tools,
such as AI coding assistants, belong in Skills; Summary names one only when the vacancy
or an owner instruction names that tool.
"""

import re

STYLE_POLICY_VERSION = "voice-summary-tools-v1"

_SENTENCE_START = r"(?:^|(?<=[.!?;:])\s+|(?<=\n))"
_THIRD_PERSON = {
    "en": re.compile(
        _SENTENCE_START
        + r"(Uses|Utili[sz]es|Leverages|Employs|Applies|Builds|Develops|Designs|Implements|"
        r"Creates|Writes|Maintains|Delivers|Brings|Combines|Speciali[sz]es|Focuses|Works|"
        r"Has|Holds|Possesses|Owns|Leads|Drives|Ensures|Enjoys|Thrives|Contributes|"
        r"Collaborates|Optimi[sz]es|Mentors|Excels|Adopts|Relies|Practices|Explores|"
        r"He|She|His|Her)\b"
        r"|\bthe candidate\b",
        re.IGNORECASE,
    ),
    "ru": re.compile(
        _SENTENCE_START + r"(Использует|Применяет|Разрабатывает|Проектирует|Создаёт|Создает|Пишет|"
        r"Владеет|Обладает|Имеет|Специализируется|Работает|Руководит|Занимается|"
        r"Он|Она|Его|Её|Ее)(?![\wа-яё])"
        r"|(?<![\wа-яё])кандидат(?![\wа-яё])",
        re.IGNORECASE,
    ),
}
_AI_TOOLS = re.compile(
    r"(?<![\w-])(Claude Code|Codex|GitHub Copilot|Copilot|Cursor|ChatGPT)(?![\w-])",
    re.IGNORECASE,
)


def style_context():
    return dict(
        policy_version=STYLE_POLICY_VERSION,
        voice="English: impersonal or first person, never third person; Russian: first person.",
        summary_tools="Keep AI coding assistants and other generic tools in Skills, "
        "not Summary, unless the vacancy or an owner instruction names that tool.",
    )


def style_findings(content, language, vacancy_text="", instructions=""):
    findings = []
    voice = _THIRD_PERSON.get(language)
    named = (vacancy_text or "").casefold() + "\n" + (instructions or "").casefold()
    for block in content.blocks:
        for entry in block.entries:
            match = voice.search(entry.text) if voice else None
            if match:
                findings.append(
                    dict(
                        binding_id=block.binding_id,
                        fact_ids=list(dict.fromkeys(entry.fact_ids))[:30],
                        message=f'Third-person wording "{match.group().strip()}" describes the '
                        "candidate from outside. Rewrite it impersonally or in the first person "
                        + (
                            '(for example "Experienced with ..." or "Built ...").'
                            if language == "en"
                            else '(например, "Использую ..." или "Разработал ...").'
                        ),
                    )
                )
            if block.binding_id != "summary":
                continue
            tools = [
                tool
                for tool in dict.fromkeys(m.group(1) for m in _AI_TOOLS.finditer(entry.text))
                if tool.casefold() not in named
            ]
            if tools:
                findings.append(
                    dict(
                        binding_id=block.binding_id,
                        fact_ids=list(dict.fromkeys(entry.fact_ids))[:30],
                        message="Summary names generic development tools the vacancy does not name: "
                        + ", ".join(tools)
                        + ". Remove them from Summary; keep supported tools in Skills.",
                    )
                )
    return findings
