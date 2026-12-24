"""Host worker artifact transfer over the service's exec channel.

The internal network gives the host no route to the writer container, so the host worker
reads and writes artifacts through `docker compose exec` with the same rules as the HTTP
worker role: any kind may be read; only PDF, LaTeX and diagnostics may be written.
"""

from base64 import b64decode, b64encode
import binascii
import json
from uuid import UUID

from .artifacts import ArtifactStore

WRITABLE_KINDS = {"pdf", "latex", "diagnostics"}


def request_limit(max_bytes):
    """Largest JSON request an exec transfer may carry: base64 content plus headers."""
    return (max_bytes + 2) // 3 * 4 + 4096


def _identity(request):
    owner = request.get("owner_id")
    if not isinstance(owner, str) or not owner or len(owner) > 100:
        raise ValueError("invalid owner")
    return owner, UUID(str(request.get("job_id")))


def artifact_get(store: ArtifactStore, request):
    owner, job = _identity(request)
    ident = UUID(str(request.get("artifact_id")))
    item = store.metadata(owner, job, ident)
    with store.open(owner, job, ident) as content:
        data = content.read(store.max_bytes + 1)
    if len(data) != item.size_bytes:
        raise ValueError("artifact unavailable")
    return {"metadata": item.model_dump(mode="json"), "content": b64encode(data).decode()}


def artifact_put(store: ArtifactStore, request):
    owner, job = _identity(request)
    kind = request.get("kind")
    filename = request.get("filename")
    if kind not in WRITABLE_KINDS or not isinstance(filename, str):
        raise ValueError("invalid artifact")
    try:
        data = b64decode(request.get("content") or "", validate=True)
    except (binascii.Error, TypeError):
        raise ValueError("invalid artifact") from None
    if not 0 < len(data) <= store.max_bytes:
        raise ValueError("invalid artifact")
    return store.put(owner, job, kind, data, filename=filename).model_dump(mode="json")


def handle(store: ArtifactStore, command, raw):
    if len(raw) > request_limit(store.max_bytes):
        raise ValueError("artifact request too large")
    request = json.loads(raw)
    if not isinstance(request, dict):
        raise ValueError("invalid artifact request")
    return (artifact_get if command == "artifact-get" else artifact_put)(store, request)
