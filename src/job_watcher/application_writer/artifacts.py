"""Immutable private files addressed by opaque IDs, never caller-provided paths."""

from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import stat
import tempfile
from uuid import UUID, uuid4
from zipfile import ZipFile

from job_watcher.contracts.applications import ArtifactMetadata


def private_directory(path: Path) -> Path:
    path = path.absolute()
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("private directory must not use symlinks")
    if not path.exists():
        missing, ancestor = [], path
        while not ancestor.exists():
            missing.append(ancestor)
            ancestor = ancestor.parent
        for directory in reversed(missing):
            directory.mkdir(mode=0o700)
    if not path.is_dir() or path.stat().st_mode & 0o077:
        raise ValueError("private directory requires owner-only permissions")
    return path


def private_write(path: Path, data: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def extract_template_archive(data: bytes, root: Path, max_bytes: int) -> None:
    with ZipFile(BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > 100 or sum(entry.file_size for entry in entries) > max_bytes:
            raise ValueError("template archive exceeds limits")
        for entry in entries:
            path = Path(entry.filename)
            if (
                path.is_absolute()
                or ".." in path.parts
                or "\\" in entry.filename
                or stat.S_ISLNK(entry.external_attr >> 16)
            ):
                raise ValueError("invalid template archive")
        archive.extractall(root)


class ArtifactStore:
    def __init__(self, root: Path, max_bytes: int = 20971520):
        self.root = private_directory(root)
        self.max_bytes = max_bytes

    def put(self, owner_id, job_id, kind, data, *, filename=None):
        if not isinstance(data, bytes) or not data or len(data) > self.max_bytes:
            raise ValueError("invalid artifact size or type")
        item = ArtifactMetadata(
            artifact_id=uuid4(),
            owner_id=owner_id,
            job_id=job_id,
            kind=kind,
            sha256=sha256(data).hexdigest(),
            size_bytes=len(data),
            filename=filename or (kind + ".bin"),
            created_at=datetime.now(UTC),
        )
        with tempfile.TemporaryDirectory(prefix=".pending-", dir=self.root) as temporary:
            directory = Path(temporary)
            private_write(directory / "content", data)
            private_write(directory / "metadata.json", item.model_dump_json().encode())
            directory.rename(self.root / item.artifact_id.hex)
        return item

    def metadata(self, owner_id, job_id, artifact_id):
        try:
            ident = UUID(str(artifact_id))
            directory = self.root / ident.hex
            if directory.is_symlink() or (directory / "metadata.json").is_symlink():
                raise ValueError("invalid artifact")
            raw = (directory / "metadata.json").read_bytes()
            if len(raw) > 4096:
                raise ValueError("invalid artifact")
            item = ArtifactMetadata.model_validate_json(raw)
            if item.owner_id != owner_id or item.job_id != job_id or item.artifact_id != ident:
                raise ValueError("invalid artifact")
            return item
        except (OSError, ValueError, TypeError):
            raise ValueError("artifact unavailable") from None

    def open(self, owner_id, job_id, artifact_id):
        item = self.metadata(owner_id, job_id, artifact_id)
        try:
            path = self.root / item.artifact_id.hex / "content"
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as stream:
                data = stream.read(self.max_bytes + 1)
            if len(data) != item.size_bytes or sha256(data).hexdigest() != item.sha256:
                raise ValueError("invalid artifact")
        except (OSError, ValueError):
            raise ValueError("artifact unavailable") from None
        return BytesIO(data)
