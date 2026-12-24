"""Compiler-image entry point. Inputs and outputs are fixed isolated mounts."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


def main():
    engine, entrypoint = sys.argv[1:]
    entry = Path(entrypoint)
    if (
        engine not in {"pdflatex", "xelatex", "lualatex"}
        or entry.is_absolute()
        or ".." in entry.parts
        or entry.suffix != ".tex"
    ):
        return 2
    output = Path("/output")
    environment = dict(
        os.environ,
        TEXMFVAR="/output/texmf-var",
        TEXMFCONFIG="/output/texmf-config",
        XDG_CACHE_HOME="/output/cache",
        openin_any="p",
        openout_any="p",
    )
    chunks = []
    for _ in range(2):
        result = subprocess.run(
            [
                engine,
                "-no-shell-escape",
                "-halt-on-error",
                "-interaction=nonstopmode",
                "-file-line-error",
                "-output-directory=/output",
                entrypoint,
            ],
            cwd="/input",
            env=environment,
            capture_output=True,
        )
        chunks.append(result.stdout + result.stderr)
        (output / "compiler.log").write_bytes(b"\n".join(chunks))
        if result.returncode:
            return 1
    pdf = output / (entry.stem + ".pdf")
    if not pdf.is_file():
        return 1
    info = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True, check=True).stdout
    pages = int(re.search(r"(?m)^Pages:\s+(\d+)", info)[1])
    text = subprocess.run(
        ["pdftotext", "-layout", str(pdf), "-"], capture_output=True, text=True, check=True
    ).stdout
    if pdf.name != "resume.pdf":
        shutil.copyfile(pdf, output / "resume.pdf")
    (output / "result.json").write_text(
        json.dumps(dict(pages=pages, text=text), ensure_ascii=False)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
