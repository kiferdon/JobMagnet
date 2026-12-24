"""Inspect a synthetic context using the actual ignore rules; contains no real secrets."""

from io import BytesIO
from pathlib import Path
import subprocess
import tarfile
import tempfile
from uuid import uuid4


def verify_build_privacy(root, log):
    ident = uuid4().hex[:12]
    tag = "jwtest-privacy:" + ident
    container = None

    def run(args):
        result = subprocess.run(args, capture_output=True, timeout=180)
        if result.returncode:
            log.write(result.stderr.decode(errors="replace"))
            log.flush()
            raise RuntimeError("synthetic build-privacy verification failed")
        return result.stdout

    marker = ("JOBMAGNIQUE_PRIVATE_MARKER_" + ident).encode()
    try:
        with tempfile.TemporaryDirectory(prefix="jwtest-privacy-") as directory:
            context = Path(directory)
            (context / ".dockerignore").write_bytes((root / ".dockerignore").read_bytes())
            (context / "Dockerfile").write_text("FROM scratch\nCOPY . /context\n")
            for name in [
                "secrets/app.json",
                "config/job_profiles/profile.txt",
                "config/profile_support/profile-one/review.json",
                "config/live.local.json",
                "private/session.data",
                "private/project-changes/proposal.json",
                "private/project-operations/id/journal.json",
                "private/model-admission/state.json",
                "private/assistant-worker/process.json",
                "private/backups/assistant/telegram_bot.json",
                "private/resumes/incoming/main.tex",
                "private/resumes/experience.md",
                "private/resumes/templates/cpp-en/4.json",
                "my/experience.md",
                "my/phrasebook.json",
                "my/templates/cpp/main.tex",
                "private/writer/templates/cpp/5.en.json",
                "private/writer/artifacts/object/content",
                "private/writer-worker/access.json",
                "private/writer-bot/access.json",
                "private/backups/writer/database.json",
                ".superpowers/sdd/2026-10-28-resume-preparation/private-probe.json",
                "account.session",
                "account.session-journal",
                "account.session-wal",
                "account.session-shm",
            ]:
                path = context / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(marker)
            public_fixture = context / "tests/fixtures/pipeline_config.json"
            public_fixture.parent.mkdir(parents=True)
            public_fixture.write_text('{"synthetic":true}\n')
            run(["docker", "build", "-q", "-t", tag, str(context)])
        container = run(["docker", "create", tag, "/unused"]).decode().strip()
        archive = run(["docker", "export", container])
        with tarfile.open(fileobj=BytesIO(archive)) as files:
            names = {member.name for member in files}
            if "context/tests/fixtures/pipeline_config.json" not in names:
                raise RuntimeError("privacy probe did not inspect its build context")
            for member in files.getmembers():
                if member.isfile():
                    stream = files.extractfile(member)
                    if stream and marker in stream.read():
                        raise RuntimeError("private marker entered Docker build context/image")
        log.write(
            "Synthetic profile, credential and session markers excluded from build context/image.\n"
        )
        log.flush()
    finally:
        if container:
            subprocess.run(["docker", "rm", container], capture_output=True, timeout=30)
        subprocess.run(["docker", "image", "rm", tag], capture_output=True, timeout=30)
