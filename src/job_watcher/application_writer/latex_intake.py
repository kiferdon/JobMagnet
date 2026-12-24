"""Bounded LaTeX span scanning for trusted ModernCV input, without execution."""

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class LatexSpan:
    command: str
    start: int
    end: int
    arguments: tuple[tuple[int, int], ...]


def _space(source, index):
    while index < len(source):
        if source[index].isspace():
            index += 1
        elif source[index] == "%":
            index = source.find("\n", index)
            if index < 0:
                return len(source)
        else:
            break
    return index


def balanced_group(source, index, opening="{", closing="}"):
    if index >= len(source) or source[index] != opening:
        raise ValueError("missing LaTeX argument")
    depth, start = 1, index + 1
    index += 1
    while index < len(source):
        c = source[index]
        if c == "\\":
            index += 2
            continue
        if c == "%":
            index = source.find("\n", index)
            if index < 0:
                break
            continue
        if c == opening:
            depth += 1
        elif c == closing:
            depth -= 1
            if depth == 0:
                return (start, index), index + 1
        index += 1
    raise ValueError("unbalanced LaTeX group")


def scan_latex(source: str) -> list[LatexSpan]:
    if len(source.encode()) > 1048576:
        raise ValueError("LaTeX source exceeds size limit")
    spans, index = [], 0
    while index < len(source):
        if source[index] == "%":
            index = source.find("\n", index)
            if index < 0:
                break
            continue
        if source[index] != "\\":
            index += 1
            continue
        match = re.match(r"\\([A-Za-z]+)\*?", source[index:])
        if not match:
            index += 2
            continue
        start, command = index, match[1]
        command_end = index + len(match[0])
        cursor = _space(source, command_end)
        if cursor < len(source) and source[cursor] == "[":
            _, cursor = balanced_group(source, cursor, "[", "]")
        args = []
        while True:
            cursor = _space(source, cursor)
            if cursor >= len(source) or source[cursor] != "{":
                break
            group, cursor = balanced_group(source, cursor)
            args.append(group)
        spans.append(LatexSpan(command, start, cursor if args else command_end, tuple(args)))
        index = command_end
    return spans


def plain_latex(text: str) -> str:
    text = re.sub(r"(?<!\\)%[^\n]*", "", text)
    text = re.sub(r"\\href\{[^}]*\}\{([^}]*)\}", r"\1", text)
    text = re.sub(r"\\(?:begin|end)\{[^}]*\}(?:\[[^\]]*\])?", " ", text)
    text = re.sub(r"\\[A-Za-z]+\*?(?:\[[^\]]*\])?", " ", text)
    text = re.sub(r"\\([%&#_$])", r"\1", text)
    return " ".join(text.translate(str.maketrans({"{": "", "}": "", "~": " "})).split())


def escape_latex(text: str) -> str:
    replacements = {
        "\\": r"\textbackslash{}",
        "{": r"\{",
        "}": r"\}",
        "$": r"\$",
        "&": r"\&",
        "#": r"\#",
        "%": r"\%",
        "_": r"\_",
        "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}",
    }
    return "".join(replacements.get(c, c) for c in text)
