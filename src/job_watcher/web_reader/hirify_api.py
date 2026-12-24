"""Bounded, fixed-origin calls to the documented Hirify Agent REST API."""

from datetime import datetime
import json
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from job_watcher.contracts.base import utc_timestamp
from job_watcher.infrastructure.jobs import JobFailure

MAX_RESPONSE = 1024 * 1024
READ_PATHS = re.compile(
    r"/(?:me|setup/status|feeds|profiles|profiles/[1-9]\d*|filters/guide|"
    r"feeds/[1-9]\d*/vacancies|vacancies/[1-9]\d*(?:/original)?|"
    r"webhooks|webhooks/[1-9]\d*/deliveries)"
)
WRITE_PATHS = {
    "POST": re.compile(
        r"/(?:filters/preview|webhooks|webhooks/[1-9]\d*/test|vacancies/[1-9]\d*/reveal)"
    ),
    "PUT": re.compile(r"/feeds/[1-9]\d*/delivery"),
}
API_CODES = {
    "unauthenticated",
    "missing_ability",
    "validation_failed",
    "not_found",
    "conflict",
    "rate_limited",
    "quota_exhausted",
    "reasonable_rate_limit_exceeded",
    "external_unavailable",
    "external_rejected",
    "internal_error",
    "access_restricted",
    "action_required",
}


class HirifyError(JobFailure):
    def __init__(self, code, *, status=0, retry_after=0, reset_at=None, notice=None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.retry_after = retry_after
        self.reset_at = reset_at
        # Notice is retained privately for owner review, never in exception text.
        self.notice = notice
        self.terminal = status in {401, 403, 404, 409, 422} or code == "hirify_invalid_response"
        self.defer = status == 429


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HirifyClient:
    def __init__(self, credentials_file: Path, *, timeout=10, opener=None):
        path = Path(credentials_file)
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise ValueError("Hirify key file must be private")
        key = path.read_text().strip()
        if not key or len(key) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in key):
            raise ValueError("invalid Hirify credential file")
        self._key = key
        self.timeout = timeout
        self.opener = opener or build_opener(NoRedirect())
        self.last_meta = {}

    def request(self, method, path, body=None, *, query=None):
        pattern = READ_PATHS if method == "GET" else WRITE_PATHS.get(method)
        if pattern is None or pattern.fullmatch(path) is None:
            raise ValueError("unsupported Hirify operation")
        url = "https://api.hirify.me/api/agent" + path
        if query:
            url += "?" + urlencode(query)
        request = Request(
            url,
            method=method,
            headers={
                "Authorization": "Bearer " + self._key,
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "JobMagnique/0.1",
            },
            data=json.dumps(body).encode() if body is not None else None,
        )
        try:
            try:
                response = self.opener.open(request, timeout=self.timeout)
            except HTTPError as error:
                response = error
            with response:
                raw = response.read(MAX_RESPONSE + 1)
                status = response.status
                headers = response.headers
        except (OSError, TimeoutError, URLError):
            raise HirifyError("hirify_transport_failure") from None
        if len(raw) > MAX_RESPONSE and status == 200:
            raise HirifyError("hirify_invalid_response")
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError):
            if status == 200:
                raise HirifyError("hirify_invalid_response", status=status) from None
            value = {}
        if not isinstance(value, dict):
            if status == 200:
                raise HirifyError("hirify_invalid_response", status=status)
            value = {}
        if status != 200 or value.get("ok") is not True:
            error = value.get("error", {})
            if not isinstance(error, dict):
                error = {}
            code = error.get("code")
            fallback = {
                401: "hirify_unauthenticated",
                403: "hirify_access_restricted",
                429: "hirify_rate_limited",
            }
            code = (
                "hirify_" + code
                if code in API_CODES
                else fallback.get(status, "hirify_api_unavailable")
            )
            delays = [error.get("retry_after"), headers.get("Retry-After")]
            retry_after = max([int(d) for d in delays if str(d).isdigit()] or [0])
            if status == 429 and not retry_after:
                retry_after = 60
            reset = None
            quota = error.get("quota")
            if isinstance(quota, dict) and isinstance(quota.get("reset_at"), str):
                try:
                    reset = utc_timestamp(datetime.fromisoformat(quota["reset_at"]))
                except ValueError:
                    pass
            raise HirifyError(
                code,
                status=status,
                retry_after=retry_after,
                reset_at=reset,
                notice=error.get("notice"),
            )
        if "data" not in value:
            raise HirifyError("hirify_invalid_response")
        self.last_meta = value.get("meta", {})
        return value["data"]

    def read_vacancy(self, vacancy_id):
        if type(vacancy_id) is not int or vacancy_id < 1:
            raise ValueError("numeric vacancy ID required")
        data = self.request("GET", f"/vacancies/{vacancy_id}")
        if not isinstance(data, dict) or data.get("vacancy_id") != vacancy_id:
            raise HirifyError("hirify_invalid_response")
        return data

    def reveal_vacancy(self, vacancy_id):
        if type(vacancy_id) is not int or vacancy_id < 1:
            raise ValueError("numeric vacancy ID required")
        data = self.request("POST", f"/vacancies/{vacancy_id}/reveal")
        if not isinstance(data, dict) or data.get("vacancy_id", vacancy_id) != vacancy_id:
            raise HirifyError("hirify_invalid_response")
        return data
