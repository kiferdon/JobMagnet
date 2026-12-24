"""One-time move of inventory role scopes from legacy hashes to start-year role IDs.

Only `Scope:` lines change. Output carries IDs and counts, never fact text.
"""

from datetime import UTC, datetime
import os
from pathlib import Path
import re

from .artifacts import private_directory, private_write
from .experience import load_experience, parse_experience
from .experience_layout import experience_entry_spans
from .templates import TemplateSnapshot

_SCOPE_LINE = re.compile(r"^Scope: (role:[a-z0-9:_-]+)$")


def scope_mapping(template_directory: Path) -> dict[str, str]:
    """Map each stored (legacy) role scope to the ID derived from the same entry."""
    mapping = {}
    for path in sorted(template_directory.glob("*/*.json")):
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("unsafe template snapshot")
        template = TemplateSnapshot.model_validate_json(path.read_bytes())
        stored = [entry.scope_id for entry in template.experience_entries]
        if not stored:
            continue
        derived = [entry.scope_id for entry in experience_entry_spans(template.source)]
        if len(stored) != len(derived):
            raise ValueError("template experience entries changed shape")
        for old, new in zip(stored, derived):
            if old == new:
                continue
            if mapping.setdefault(old, new) != new:
                raise ValueError("one legacy role scope maps to several role IDs")
    return mapping


def rescope_text(text: str, mapping: dict[str, str]):
    lines, changed, unmapped = [], 0, set()
    for line in text.split("\n"):
        match = _SCOPE_LINE.match(line)
        if match and match[1] in mapping:
            line = "Scope: " + mapping[match[1]]
            changed += 1
        elif match and re.fullmatch(r"role:[0-9a-f]{20}", match[1]):
            unmapped.add(match[1])
        lines.append(line)
    return "\n".join(lines), changed, sorted(unmapped)


def rescope_inventory(
    experience_file: Path,
    template_directory: Path,
    *,
    apply=False,
    now=None,
    backup_directory: Path | None = None,
):
    mapping = scope_mapping(template_directory)
    inventory = load_experience(experience_file)
    original = experience_file.read_bytes()
    if inventory.sha256 != parse_experience(original).sha256:
        raise ValueError("experience inventory changed during rescope")
    text, changed, unmapped = rescope_text(original.decode("utf-8"), mapping)
    result = dict(mapping=mapping, changed=changed, unmapped=unmapped, applied=False)
    if not apply or not changed:
        return result
    parse_experience(text.encode())
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%S%fZ")
    backups = private_directory(backup_directory or experience_file.parent / "backups")
    backup = f"{experience_file.stem}-{stamp}{experience_file.suffix}"
    private_write(backups / backup, original)
    temporary = experience_file.with_name(f".{experience_file.name}.{stamp}.tmp")
    private_write(temporary, text.encode())
    try:
        if experience_file.read_bytes() != original:
            raise ValueError("experience inventory changed during rescope")
        os.replace(temporary, experience_file)
    finally:
        temporary.unlink(missing_ok=True)
    # The live writer bind-mounts this single file, so it sees the new file only after a
    # restart; the host replaced it atomically rather than editing it in place.
    result.update(applied=True, backup=str(backups / backup), restart_writer=True)
    return result
