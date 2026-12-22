"""Provider adapters for IPv4 replacement APIs."""
from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import ceil
from typing import Any, Mapping, Optional

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError


LALA_API_URL = "https://lala.gg/modules/addons/lightsailIpChange/api.php"
_NO_JSON = object()
_FIELD_NAMES = frozenset((
    "ok", "success", "job", "job_id", "jobId", "id", "data", "result", "error",
    "errors", "code", "error_code", "message", "detail", "status", "state",
    "token", "ip", "ipv4", "key", "idempotency_key",
))
_CONFLICT_CODES = frozenset((
    "change_in_progress", "request_in_progress", "job_in_progress", "idempotency_conflict", "idempotency_key_reused",
))
_DIAGNOSTIC_CODES = _CONFLICT_CODES | {"invalid_token", "rate_limited", "invalid_request",
                                        "unauthorized", "forbidden"}
_JSON_TYPES = {dict: "object", list: "array", str: "string", int: "number",
               float: "number", bool: "boolean", type(None): "null"}


def _provider_code(body):
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    codes = (body.get("code"), body.get("error_code"), error.get("code") if isinstance(error, dict) else error)
    for code in codes:
        if isinstance(code, str) and code.strip().lower() == "change_in_progress":
            return "change_in_progress"
    return next((code for code in codes if code is not None), None)


def _post_summary(body, code):
    # Dynamic keys and unrecognized codes can themselves be secrets.
    if code is None and isinstance(body, dict):
        code = body.get("error_code")
    normalized = code.strip().lower() if isinstance(code, str) else None
    label = normalized if normalized in _DIAGNOSTIC_CODES else ("absent" if code is None else "redacted")
    fields = []

    def visit(value, path, depth):
        fields.append(path + "=" + _JSON_TYPES.get(type(value), "unavailable"))
        if depth >= 3:
            return
        if isinstance(value, dict):
            for name, child in value.items():
                if len(fields) >= 20:
                    break
                visit(child, path + "." + (name if name in _FIELD_NAMES else "*"), depth + 1)
        elif isinstance(value, list) and value:
            visit(value[0], path + "[]", depth + 1)

    visit(body, "$", 0)
    return "provider_code=" + label + ", JSON " + ", ".join(fields)


class ProviderError(RuntimeError):
    """Provider call failure.

    ``not_sent`` is True only when the HTTP request provably never left this
    host (TCP connect failed or timed out). Every other transport failure is
    ambiguous: the provider may or may not have executed the request.
    ``detail`` holds only exception class names / an HTTP status, never
    exception text, URLs or headers, so it is safe to store in history.
    """

    def __init__(self, message: str, *, kind: str = "error", retry_after: Optional[int] = None,
                 status_code: Optional[int] = None, not_sent: bool = False, detail: str = "",
                 job_id: Optional[str] = None):
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after
        self.status_code = status_code
        self.not_sent = not_sent
        self.detail = detail
        self.job_id = job_id
        self.response_summary = ""

    def diagnostic(self) -> str:
        parts = [self.kind]
        if self.status_code is not None:
            parts.append("HTTP %d" % self.status_code)
        if self.response_summary:
            parts.append(self.response_summary)
        elif self.detail:
            parts.append(self.detail)
        return ", ".join(parts)


def _connect_failure(exc: Exception) -> str:
    """Return a class name when ``exc`` proves no request bytes were sent, else ''.

    Only a failed/timed-out TCP connect (including DNS resolution) qualifies.
    Read timeouts, resets/aborts after connect, TLS, proxy and unknown errors
    are NOT proof and stay ambiguous.
    """
    if isinstance(exc, requests.ConnectTimeout):
        return "ConnectTimeout"
    if isinstance(exc, (requests.exceptions.ProxyError, requests.exceptions.SSLError)):
        return ""
    if isinstance(exc, requests.ConnectionError) and exc.args:
        reason = exc.args[0]
        if isinstance(reason, MaxRetryError):
            reason = reason.reason
        if isinstance(reason, NewConnectionError):
            return type(reason).__name__
    return ""


def _exception_names(exc: Exception) -> str:
    names = [type(exc).__name__]
    reason = exc.args[0] if exc.args else None
    if isinstance(reason, MaxRetryError):
        reason = reason.reason
    if isinstance(reason, BaseException) and type(reason).__name__ not in names:
        names.append(type(reason).__name__)
    return "/".join(names)


@dataclass(frozen=True)
class ProviderResponse:
    ok: bool
    status_code: int
    body: Any
    retry_after: Optional[int] = None
    response_summary: str = ""

    @property
    def job_status(self) -> Optional[str]:
        job = self.body.get("job") if self.ok and isinstance(self.body, dict) else None
        status = job.get("status") if isinstance(job, dict) else None
        # Only publish known labels. Provider strings can contain private data.
        if isinstance(status, str):
            label = status.strip().lower()
            if label in ("queued", "pending", "running", "processing", "in_progress",
                         "completed", "unchanged", "blocked", "succeeded", "success", "failed", "cancelled", "canceled"):
                return label
        return None

    def status_for_job(self, job_id: str) -> Optional[str]:
        label = self.job_status
        if label:
            for fields, key in ((self.body["job"], "id"), (self.body, "job_id"), (self.body, "jobId")):
                if key in fields:
                    value = fields[key]
                    if type(value) not in (int, str) or str(value).strip() != job_id:
                        return None
        return label


class IpChangeProvider:
    name = "base"

    def request_change(self, token: str, idempotency_key: str, timeout: float = 8.0) -> ProviderResponse:
        raise NotImplementedError

    def get_job(self, token: str, job_id: str, timeout: float = 8.0) -> ProviderResponse:
        raise NotImplementedError


class LalaLightsailProvider(IpChangeProvider):
    name = "lala.gg"

    def __init__(self, endpoint: str = LALA_API_URL, session: Any = None):
        self.endpoint = endpoint
        self.session = session or requests

    @staticmethod
    def _headers(token: str, idempotency_key: Optional[str] = None) -> Mapping[str, str]:
        headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "RelayManager-IPChange/8.9.9.119",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    @staticmethod
    def _retry_after(response: Any) -> Optional[int]:
        value = response.headers.get("Retry-After") if getattr(response, "headers", None) else None
        try:
            return min(2_147_483_647, max(0, int(value)))
        except (TypeError, ValueError):
            pass
        try:
            deadline = parsedate_to_datetime(value)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            return min(2_147_483_647, max(0, ceil((deadline - datetime.now(timezone.utc)).total_seconds())))
        except (TypeError, ValueError, OverflowError):
            return None

    @staticmethod
    def _body(response: Any) -> Any:
        try:
            return response.json()
        except (ValueError, TypeError, RecursionError):
            return _NO_JSON

    def _call(self, method: str, token: str, *, key: Optional[str] = None,
              job_id: Optional[str] = None, timeout: float = 8.0,
              payload: Optional[dict] = None) -> ProviderResponse:
        url = self.endpoint
        if job_id:
            # The documented query parameter is deliberately the only URL
            # construction used here; job response internals remain opaque.
            url += "?id=" + requests.utils.quote(str(job_id), safe="")
        try:
            response = self.session.request(
                method, url, headers=dict(self._headers(token, key)),
                json=payload, timeout=timeout, allow_redirects=False,
            )
        except requests.Timeout as exc:
            not_sent = _connect_failure(exc)
            raise ProviderError("provider timeout", kind="timeout", not_sent=bool(not_sent),
                                detail=_exception_names(exc)) from exc
        except requests.RequestException as exc:
            not_sent = _connect_failure(exc)
            raise ProviderError("provider network error", kind="network", not_sent=bool(not_sent),
                                detail=_exception_names(exc)) from exc

        retry_after = self._retry_after(response)
        status = response.status_code
        body = self._body(response) if method == "POST" or status == 409 or 200 <= status < 300 else _NO_JSON
        code = _provider_code(body)
        summary = _post_summary(body, code) if method == "POST" else ""
        try:
            self._check_status(status, retry_after, body, code)
        except ProviderError as exc:
            exc.response_summary = summary
            raise
        return ProviderResponse(isinstance(body, dict) and body.get("ok") is True,
                                status, None if body is _NO_JSON else body, retry_after, summary)

    @staticmethod
    def _check_status(status, retry_after, body, code):
        if status == 429:
            raise ProviderError("provider rate limited", kind="rate_limited", retry_after=retry_after,
                                status_code=status)
        if status == 409:
            code = code.strip().lower() if isinstance(code, str) else None
            # Only report recognized machine-readable hints. Free-form error
            # text can contain credentials and doesn't establish retry safety.
            detail = code if code in _CONFLICT_CODES else ""
            raise ProviderError("provider conflict", kind="conflict", retry_after=retry_after,
                                status_code=status, detail=detail,
                                job_id=explicit_scalar_job_id(body, nested=False))
        if status in (401, 403):
            raise ProviderError("provider token rejected", kind="invalid_token", status_code=status, retry_after=retry_after)
        if status >= 500:
            raise ProviderError("provider unavailable", kind="temporary", retry_after=retry_after,
                                status_code=status)
        if status >= 400:
            raise ProviderError("provider request rejected", kind="rejected", status_code=status, retry_after=retry_after)
        if not 200 <= status < 300:
            raise ProviderError("provider returned an unexpected HTTP status", kind="temporary",
                                status_code=status, retry_after=retry_after)

    def request_change(self, token: str, idempotency_key: str, timeout: float = 8.0) -> ProviderResponse:
        return self._call("POST", token, key=idempotency_key, timeout=timeout,
                          payload={"acknowledge_downtime": True})

    def get_job(self, token: str, job_id: str, timeout: float = 8.0) -> ProviderResponse:
        return self._call("GET", token, job_id=job_id, timeout=timeout)


def new_idempotency_key() -> str:
    return secrets.token_hex(16)


def explicit_scalar_job_id(body: Any, *, nested: bool = True) -> Optional[str]:
    """Read job.id or a scalar job/job_id/jobId. Conflicting IDs are ambiguous."""
    if not isinstance(body, dict):
        return None
    job = body.get("job")
    if nested and isinstance(job, dict):
        job = job.get("id")
    ids = {
        str(value).strip() for value in (job, body.get("job_id"), body.get("jobId"))
        if type(value) in (str, int) and str(value).strip()
    }
    if len(ids) == 1:
        value = ids.pop()
        if len(value) <= 256 and all(char.isprintable() for char in value):
            return value
    return None
