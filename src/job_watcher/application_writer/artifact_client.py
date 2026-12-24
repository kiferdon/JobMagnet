"""Bounded private artifact transport shared by the host worker and bot."""

from hashlib import sha256
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler

from job_watcher.contracts.applications import ArtifactMetadata


class ArtifactError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ArtifactClient:
    def __init__(self, base_url, token, *, max_bytes=20971520, timeout=20):
        parts = urlsplit(base_url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
        ):
            raise ValueError("invalid private artifact endpoint")
        if not isinstance(token, str) or not token:
            raise ValueError("artifact service credential required")
        self.base = base_url.rstrip("/")
        self.token = token
        self.max_bytes = max_bytes
        self.timeout = timeout
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def _headers(self, owner, job):
        return {"Authorization": "Bearer " + self.token, "X-Owner-ID": owner, "X-Job-ID": str(job)}

    def download(self, item):
        request = Request(
            self.base + "/artifacts/" + str(item.artifact_id),
            headers=self._headers(item.owner_id, item.job_id),
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                if (
                    response.headers.get("X-Content-SHA256") != item.sha256
                    or int(response.headers.get("Content-Length", "0")) != item.size_bytes
                    or item.size_bytes > self.max_bytes
                ):
                    raise ValueError("artifact metadata mismatch")
                data = response.read(self.max_bytes + 1)
            if len(data) != item.size_bytes or sha256(data).hexdigest() != item.sha256:
                raise ValueError("artifact checksum mismatch")
            return data
        except (HTTPError, URLError, OSError, ValueError) as error:
            if isinstance(error, HTTPError):
                error.close()
            raise ArtifactError("artifact_unavailable") from None

    def upload(self, owner, job, kind, filename, data):
        if not data or len(data) > self.max_bytes:
            raise ArtifactError("artifact_too_large")
        headers = self._headers(owner, job)
        headers.update(
            {
                "X-Artifact-Kind": kind,
                # HTTP headers are Latin-1; a CV name may be Cyrillic.
                "X-Artifact-Filename": quote(filename, safe=""),
                "Content-Type": "application/octet-stream",
            }
        )
        request = Request(self.base + "/artifacts", data=data, headers=headers, method="POST")
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                item = ArtifactMetadata.model_validate_json(response.read(4097))
            if (
                item.owner_id != owner
                or item.job_id != job
                or item.kind != kind
                or item.sha256 != sha256(data).hexdigest()
                or item.size_bytes != len(data)
            ):
                raise ValueError("artifact upload mismatch")
            return item
        except (HTTPError, URLError, OSError, ValueError) as error:
            if isinstance(error, HTTPError):
                error.close()
            raise ArtifactError("artifact_upload_unavailable") from None
