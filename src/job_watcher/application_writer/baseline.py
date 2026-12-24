"""Compile and record a template baseline with the locked LaTeX compiler (host command).

A baseline proves the unmodified template compiles within its page limit with the pinned
compiler image. The catalog publishes only templates that have one.
"""

from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from uuid import uuid4

from .artifacts import extract_template_archive, private_write
from .compiler import CompilerSettings, compile_resume
from .templates import read_snapshot, snapshot_path

_BASELINE_FIELDS = {"baseline_pdf", "baseline_pages", "baseline_overflows_pt", "compiler_image_id"}


def locked_image_id(lock_file: Path) -> str:
    value = json.loads(lock_file.read_bytes()).get("compiler_image_id")
    if not isinstance(value, str) or not value.startswith("sha256:"):
        raise ValueError("compiler lock lacks an image ID")
    return value


def record_baseline(
    template_directory: Path,
    template_id: str,
    version: int,
    language: str,
    store,
    *,
    image: str,
    lock_file: Path,
    resolve_image,
    timeout_seconds: int = 60,
    compiler=compile_resume,
):
    path = snapshot_path(template_directory, template_id, version, language)
    template = read_snapshot(path)
    meta = template.metadata
    if (meta.template_id, meta.version, meta.language) != (template_id, version, language):
        raise ValueError("template selection mismatch")
    image_id = resolve_image(image)
    if image_id != locked_image_id(lock_file):
        raise ValueError("compiler image differs from the locked image")
    archive = store.open(meta.owner_id, template.artifact.job_id, template.artifact.artifact_id)
    with tempfile.TemporaryDirectory(prefix="resume-baseline-") as temporary:
        bundle = Path(temporary)
        extract_template_archive(archive.read(), bundle, store.max_bytes)
        source = bundle / meta.entrypoint
        if sha256(source.read_bytes()).hexdigest() != template.source_sha256:
            raise ValueError("template source checksum mismatch")
        result = compiler(
            bundle,
            CompilerSettings(
                image=image_id,
                engine=meta.compiler,
                entrypoint=meta.entrypoint,
                language=meta.language,
                max_pages=meta.max_pages,
                timeout_seconds=timeout_seconds,
                measure_baseline=True,
            ),
        )
    pdf = store.put(
        meta.owner_id,
        template.artifact.job_id,
        "pdf",
        result.pdf,
        filename=f"{meta.template_id}-{meta.version}-{meta.language}-baseline.pdf",
    )
    updated = template.model_copy(
        update=dict(
            baseline_pdf=pdf,
            baseline_pages=result.pages,
            baseline_overflows_pt=list(result.overflows_pt),
            compiler_image_id=image_id,
        )
    )
    # Only baseline fields change; source, layout and bindings stay as registered.
    if updated.model_dump(exclude=_BASELINE_FIELDS) != read_snapshot(path).model_dump(
        exclude=_BASELINE_FIELDS
    ):
        raise ValueError("template snapshot changed during baseline")
    temporary_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    private_write(temporary_path, updated.model_dump_json().encode())
    try:
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)
    return dict(
        template=meta.template_id,
        version=meta.version,
        language=meta.language,
        pages=result.pages,
        overflows=len(result.overflows_pt),
        compiler_image_id=image_id,
    )
