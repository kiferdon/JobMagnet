"""Bounded offline Docker compilation, returning bytes rather than container paths."""

from dataclasses import dataclass, field
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Literal
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

from pydantic import Field

from job_watcher.contracts.base import WireModel


class CompilerSettings(WireModel):
    image: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_./:@-]{0,255}$")
    engine: Literal["pdflatex", "xelatex", "lualatex"]
    entrypoint: str = "main.tex"
    language: Literal["en", "ru"] = "en"
    max_pages: int = Field(default=2, ge=1, le=10)
    timeout_seconds: int = Field(default=60, ge=1, le=180)
    max_overflow_pt: float = Field(default=0.5, ge=0, le=1)
    allowed_overflows_pt: list[float] = Field(default_factory=list, max_length=1000)
    measure_baseline: bool = False
    max_bytes: int = Field(default=20971520, ge=1024, le=52428800)


class CompileError(RuntimeError):
    def __init__(self, code, diagnostics=b""):
        super().__init__(code)
        self.code = code
        self.diagnostics = diagnostics


@dataclass(frozen=True)
class CompiledResume:
    pdf: bytes = field(repr=False)
    source_zip: bytes = field(repr=False)
    text: str = field(repr=False)
    pages: int
    diagnostics: bytes = field(default=b"", repr=False)
    overflows_pt: tuple[float, ...] = ()


def validate_quality(info, settings):
    if type(info.get("pages")) is not int or not 1 <= info["pages"] <= settings.max_pages:
        raise CompileError("resume_page_limit")
    if not isinstance(info.get("text"), str) or not info["text"].strip():
        raise CompileError("resume_text_missing")
    if settings.language == "ru" and not re.search(r"[А-Яа-яЁё]", info["text"]):
        raise CompileError("resume_language_missing")
    log = info.get("log", "")
    if "Missing character:" in log:
        raise CompileError("resume_missing_glyph")
    overflows = [
        float(value)
        for value in re.findall(r"Overfull \\[hv]box \(([0-9.]+)pt too (?:wide|high)\)", log)
    ]
    allowed = list(settings.allowed_overflows_pt)
    if not settings.measure_baseline:
        for overflow in overflows:
            if overflow <= settings.max_overflow_pt:
                continue
            match = next((value for value in allowed if abs(value - overflow) < 0.05), None)
            if match is None:
                raise CompileError("resume_layout_overflow")
            allowed.remove(match)


def compile_resume(
    bundle: Path, settings: CompilerSettings, *, runner=subprocess.run
) -> CompiledResume:
    entry = Path(settings.entrypoint)
    if entry.is_absolute() or ".." in entry.parts or entry.suffix != ".tex" or bundle.is_symlink():
        raise CompileError("invalid_compile_input")
    files = sorted(bundle.rglob("*"))
    if (
        any(p.is_symlink() for p in files)
        or len(files) > 100
        or sum(p.stat().st_size for p in files if p.is_file()) > settings.max_bytes
    ):
        raise CompileError("invalid_compile_input")
    if not (bundle / entry).is_file():
        raise CompileError("invalid_compile_input")
    with tempfile.TemporaryDirectory(prefix="resume-compile-") as temporary:
        root = Path(temporary)
        incoming, outgoing = root / "input", root / "output"
        shutil.copytree(bundle, incoming)
        outgoing.mkdir()
        for path in [incoming, *incoming.rglob("*")]:
            path.chmod(0o755 if path.is_dir() else 0o644)
        uid, gid = os.getuid(), os.getgid()
        if uid == 0:
            uid, gid = 10001, 10001
            os.chown(outgoing, uid, gid)
        name = "jw-resume-" + uuid4().hex
        args = [
            "docker",
            "run",
            "--rm",
            "--pull",
            "never",
            "--name",
            name,
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "64",
            "--memory",
            "768m",
            "--cpus",
            "1",
            "--ulimit",
            f"fsize={settings.max_bytes}:{settings.max_bytes}",
            "--user",
            f"{uid}:{gid}",
            "--tmpfs",
            "/tmp:rw,nosuid,noexec,size=67108864,mode=1777",
            "--mount",
            f"type=bind,src={incoming},dst=/input,readonly",
            "--mount",
            f"type=bind,src={outgoing},dst=/output",
            "--entrypoint",
            "/usr/bin/timeout",
            settings.image,
            "--signal=KILL",
            str(settings.timeout_seconds) + "s",
            "python",
            "/compiler/compile_resume.py",
            settings.engine,
            settings.entrypoint,
        ]
        try:
            completed = runner(
                args, capture_output=True, timeout=settings.timeout_seconds, check=False
            )
        except subprocess.TimeoutExpired:
            runner(["docker", "rm", "-f", name], capture_output=True, timeout=15, check=False)
            raise CompileError("resume_compile_timeout") from None
        except OSError:
            raise CompileError("compiler_unavailable") from None
        diagnostics = (completed.stdout or b"") + (completed.stderr or b"")
        if completed.returncode:
            if (outgoing / "compiler.log").is_file():
                diagnostics += (outgoing / "compiler.log").read_bytes()[:200000]
            raise CompileError("resume_compile_failed", diagnostics[:200000])
        try:
            info = json.loads((outgoing / "result.json").read_bytes())
            if not isinstance(info, dict):
                raise ValueError("invalid compile metadata")
            log = (outgoing / "compiler.log").read_bytes()[:200000]
            info["log"] = log.decode("utf-8", errors="replace")
            try:
                validate_quality(info, settings)
            except CompileError as error:
                raise CompileError(error.code, log) from None
            pdf = (outgoing / "resume.pdf").read_bytes()
            if not pdf.startswith(b"%PDF-") or len(pdf) > settings.max_bytes:
                raise CompileError("resume_pdf_invalid")
        except (OSError, ValueError, KeyError):
            raise CompileError("resume_compile_result_invalid", diagnostics[:200000]) from None
        output = BytesIO()
        with ZipFile(output, "w", ZIP_DEFLATED) as archive:
            for path in files:
                if path.is_file():
                    archive.writestr(path.relative_to(bundle).as_posix(), path.read_bytes())
        if len(output.getvalue()) > settings.max_bytes:
            raise CompileError("resume_source_bundle_too_large")
        return CompiledResume(
            pdf=pdf,
            source_zip=output.getvalue(),
            text=info["text"],
            pages=info["pages"],
            diagnostics=log,
            overflows_pt=tuple(
                float(value)
                for value in re.findall(
                    r"Overfull \\[hv]box \(([0-9.]+)pt too (?:wide|high)\)", info["log"]
                )
            ),
        )
