"""Host inference/compiler actor. Writer CLI owns every durable transition."""

import argparse
from base64 import b64decode, b64encode
import binascii
from datetime import UTC, datetime
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
from threading import Event
from zipfile import BadZipFile

from job_watcher.application_writer.artifact_client import ArtifactClient, ArtifactError
from job_watcher.application_writer.artifacts import extract_template_archive as _extract
from job_watcher.application_writer.codex import WriterCodexClient, WriterModelError
from job_watcher.application_writer.compiler import CompilerSettings, CompileError, compile_resume
from job_watcher.application_writer.repository import GenerationClaim
from job_watcher.application_writer.review import validate_review
from job_watcher.application_writer.tailoring import validate_tailoring
from job_watcher.application_writer.templates import render_template, resume_title
from job_watcher.contracts.applications import ArtifactMetadata, DraftCompleted
from job_watcher.exec_session import compose_command

from .inference_admission import (
    admitted_worker,
    call_model,
    ensure_turn,
    release_turn,
    set_stage_heartbeat,
)


def service_command(root, command, payload=None, timeout=30):
    if command == "matcher-ready":
        from .codex_worker import service_command as matcher_command

        return matcher_command(root, "codex-ready")
    prefix = [
        "docker",
        "compose",
        "-p",
        "jobmagnique-live",
        "-f",
        str(root / "compose.yaml"),
        "-f",
        str(root / "docker" / "compose.live.yaml"),
    ]
    try:
        return compose_command(
            prefix, root, "application-writer", command, payload, timeout=timeout
        )
    except RuntimeError:
        raise RuntimeError("writer_command_unavailable") from None


def resolve_image(image):
    result = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode:
        raise CompileError("compiler_unavailable")
    return result.stdout.strip()


class ExecArtifactClient:
    """Artifact transfer through the writer's exec channel.

    The internal network is isolated from the host, so the host worker cannot reach the
    writer's HTTP artifact endpoint; it uses the same `docker compose exec` channel as its
    claims and completions, and verifies sizes and checksums as the HTTP client does.
    """

    def __init__(self, root, *, command=service_command, max_bytes=20971520, timeout=120):
        self.root = root
        self.command = command
        self.max_bytes = max_bytes
        self.timeout = timeout

    def _call(self, name, payload, code):
        try:
            return self.command(self.root, name, payload, timeout=self.timeout)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            raise ArtifactError(code) from None

    def download(self, item):
        result = self._call(
            "artifact-get",
            dict(
                owner_id=item.owner_id,
                job_id=str(item.job_id),
                artifact_id=str(item.artifact_id),
            ),
            "artifact_unavailable",
        )
        try:
            metadata = ArtifactMetadata.model_validate_json(json.dumps(result["metadata"]))
            data = b64decode(result["content"], validate=True)
            if (
                metadata.artifact_id != item.artifact_id
                or metadata.sha256 != item.sha256
                or metadata.size_bytes != item.size_bytes
                or item.size_bytes > self.max_bytes
                or len(data) != item.size_bytes
                or sha256(data).hexdigest() != item.sha256
            ):
                raise ValueError("artifact checksum mismatch")
        except (KeyError, TypeError, ValueError, binascii.Error):
            raise ArtifactError("artifact_unavailable") from None
        return data

    def upload(self, owner, job, kind, filename, data):
        if not data or len(data) > self.max_bytes:
            raise ArtifactError("artifact_too_large")
        result = self._call(
            "artifact-put",
            dict(
                owner_id=owner,
                job_id=str(job),
                kind=kind,
                filename=filename,
                content=b64encode(data).decode(),
            ),
            "artifact_upload_unavailable",
        )
        try:
            item = ArtifactMetadata.model_validate_json(json.dumps(result))
            if (
                item.owner_id != owner
                or item.job_id != job
                or item.kind != kind
                or item.sha256 != sha256(data).hexdigest()
                or item.size_bytes != len(data)
            ):
                raise ValueError("artifact upload mismatch")
        except (TypeError, ValueError):
            raise ArtifactError("artifact_upload_unavailable") from None
        return item


def artifact_client(root):
    path = root / "private/writer-worker/access.json"
    if path.is_symlink() or path.stat().st_mode & 0o077 or path.stat().st_size > 4096:
        raise ArtifactError("artifact_credentials_unavailable")
    value = json.loads(path.read_bytes())
    if value.get("transport") == "docker-internal":
        return ExecArtifactClient(root)
    return ArtifactClient(value["base_url"], value["token"])


@admitted_worker("writer")
def run_writer_once(
    root,
    *,
    command=service_command,
    client_factory=WriterCodexClient,
    reviewer_factory=WriterCodexClient,
    compiler=compile_resume,
    artifacts=None,
    image_resolver=resolve_image,
):
    raw = command(root, "writer-claim")
    if not raw:
        return False
    claim = GenerationClaim.model_validate_json(json.dumps(raw))
    serialized = claim.model_dump(mode="json")
    set_stage_heartbeat(
        claim.request.job_id, lambda: command(root, "writer-heartbeat", {"claim": serialized})
    )
    usage = {}
    terminal = False
    invocation_token = None

    def reserve(name):
        nonlocal invocation_token, usage, terminal
        ensure_turn()
        grant = command(root, name, dict(claim=serialized))
        if grant.get("error_code"):
            terminal = grant["error_code"] not in {"writer_daily_budget"}
            raise WriterModelError(grant["error_code"])
        invocation_token = grant.get("token")
        usage = {}
        return grant

    def review_and_correct(response):
        nonlocal invocation_token, usage
        while True:
            grant = reserve("writer-validation-claim")
            if grant.get("report") is not None:
                release_turn()
                report = validate_review(grant["report"], claim, response)
            else:
                report, usage = call_model(
                    lambda: reviewer_factory(claim.options).review(claim, response)
                )
                report = validate_review(report, claim, response)
                command(
                    root,
                    "writer-validation",
                    dict(
                        claim=serialized,
                        response=report,
                        usage=usage,
                        invocation_token=invocation_token,
                    ),
                )
                invocation_token, usage = None, {}
            if not report["findings"]:
                return response, validate_tailoring(response, claim)
            reserve("writer-correction-claim")
            corrected, usage = call_model(
                lambda: client_factory(claim.options).tailor(
                    claim.model_copy(update={"inference": response}),
                    review_findings=report["findings"],
                )
            )
            content = validate_tailoring(corrected, claim)
            response = content.model_dump(mode="json")
            command(
                root,
                "writer-inference",
                dict(
                    claim=serialized,
                    response=response,
                    usage=usage,
                    invocation_token=invocation_token,
                ),
            )
            invocation_token, usage = None, {}
            if content.needs_information:
                raise WriterModelError("writer_needs_information")

    try:
        image = image_resolver(claim.options.compiler_image)
        if not claim.template.baseline_pdf or claim.template.compiler_image_id != image:
            command(
                root,
                "writer-defer",
                dict(claim=serialized, error_code="resume_template_needs_baseline"),
            )
            return True
        artifacts = artifacts or artifact_client(root)
        response = claim.inference
        if response is None:
            response, usage = call_model(lambda: client_factory(claim.options).tailor(claim))
            content = validate_tailoring(response, claim)
            response = content.model_dump(mode="json")
            command(
                root, "writer-inference", dict(claim=serialized, response=response, usage=usage)
            )
        else:
            content = validate_tailoring(response, claim)
        if content.needs_information:
            command(
                root, "writer-defer", dict(claim=serialized, error_code="writer_needs_information")
            )
            return True
        response, content = review_and_correct(content.model_dump(mode="json"))
        release_turn()
        with tempfile.TemporaryDirectory(prefix="resume-layout-") as temporary:
            bundle = Path(temporary)
            _extract(
                artifacts.download(claim.template.artifact),
                bundle,
                claim.options.artifact_max_bytes,
            )
            source = bundle / claim.template.metadata.entrypoint
            if sha256(source.read_bytes()).hexdigest() != claim.template.source_sha256:
                raise ValueError("template source checksum mismatch")
            for repair in range(claim.options.repair_limit + 1):
                source.write_text(
                    render_template(
                        claim.template,
                        content.binding_content(),
                        excluded_roles=content.excluded_roles,
                        headline=content.headline,
                        owner_instructions=claim.request.instructions,
                    )
                )
                try:
                    result = compiler(
                        bundle,
                        CompilerSettings(
                            image=image,
                            engine=claim.template.metadata.compiler,
                            entrypoint=claim.template.metadata.entrypoint,
                            language=claim.request.language,
                            max_pages=claim.template.metadata.max_pages,
                            timeout_seconds=claim.options.compiler_timeout_seconds,
                            max_bytes=claim.options.artifact_max_bytes,
                            allowed_overflows_pt=claim.template.baseline_overflows_pt,
                        ),
                    )
                    break
                except CompileError as error:
                    if (
                        error.code not in {"resume_layout_overflow", "resume_page_limit"}
                        or repair >= claim.options.repair_limit
                    ):
                        terminal = error.code not in {
                            "compiler_unavailable",
                            "resume_compile_timeout",
                        }
                        raise
                    ensure_turn()
                    grant = command(
                        root, "writer-repair-claim", dict(claim=serialized, error_code=error.code)
                    )
                    if not grant.get("token"):
                        terminal = grant.get("error_code") != "writer_daily_budget"
                        raise WriterModelError(grant.get("error_code", "writer_repair_exhausted"))
                    invocation_token = grant["token"]
                    response, usage = call_model(
                        lambda repair_code=error.code: client_factory(claim.options).tailor(
                            claim.model_copy(update={"inference": response}),
                            repair_code=repair_code,
                        )
                    )
                    content = validate_tailoring(response, claim)
                    response = content.model_dump(mode="json")
                    command(
                        root,
                        "writer-inference",
                        dict(
                            claim=serialized,
                            response=response,
                            usage=usage,
                            invocation_token=invocation_token,
                        ),
                    )
                    if content.needs_information:
                        command(
                            root,
                            "writer-defer",
                            dict(claim=serialized, error_code="writer_needs_information"),
                        )
                        return True
                    invocation_token, usage = None, {}
                    response, content = review_and_correct(response)
            ident = (
                resume_title(source.read_text())
                or f"CV_{claim.request.language}_v{claim.request.revision}"
            )
            pdf = artifacts.upload(
                claim.request.owner_id, claim.request.job_id, "pdf", ident + ".pdf", result.pdf
            )
            latex = artifacts.upload(
                claim.request.owner_id,
                claim.request.job_id,
                "latex",
                ident + ".zip",
                result.source_zip,
            )
            completed = DraftCompleted(
                owner_id=claim.request.owner_id,
                session_id=claim.request.session_id,
                job_id=claim.request.job_id,
                revision=claim.request.revision,
                state_version=1,
                artifacts=[pdf, latex],
                changes=content.changes,
                unsupported_requirements=content.unsupported_requirements,
            )
            command(
                root,
                "writer-complete",
                dict(claim=serialized, result=completed.model_dump(mode="json")),
            )
    except (WriterModelError, CompileError, ArtifactError) as error:
        code = getattr(error, "code", str(error))
        if isinstance(error, CompileError) and error.diagnostics and artifacts:
            try:
                artifacts.upload(
                    claim.request.owner_id,
                    claim.request.job_id,
                    "diagnostics",
                    "compiler.log",
                    error.diagnostics,
                )
            except ArtifactError:
                pass
        command(
            root,
            "writer-defer",
            dict(
                claim=serialized,
                error_code=code,
                terminal=terminal,
                usage=usage,
                invocation_token=invocation_token,
            ),
        )
    except (ValueError, BadZipFile, OSError):
        command(
            root,
            "writer-defer",
            dict(
                claim=serialized,
                error_code="writer_invalid_result",
                usage=usage,
                invocation_token=invocation_token,
            ),
        )
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--instance", required=True)
    args = parser.parse_args(argv)
    directory = args.root / "private/writer-worker"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(directory / "run.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 1
        while not stop.is_set():
            try:
                worked = run_writer_once(args.root)
                if worked:
                    print(
                        json.dumps(
                            dict(
                                component="application_writer",
                                at=datetime.now(UTC).isoformat(),
                                worked=True,
                            )
                        ),
                        flush=True,
                    )
                else:
                    stop.wait(5)
            except Exception:
                print(
                    json.dumps(
                        dict(
                            component="application_writer",
                            at=datetime.now(UTC).isoformat(),
                            error_code="writer_worker_unavailable",
                        )
                    ),
                    flush=True,
                )
                stop.wait(30)
    finally:
        os.close(descriptor)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
