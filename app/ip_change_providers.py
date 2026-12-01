"""Provider adapters for IPv4 replacement APIs.

This module deliberately keeps provider response bodies opaque.  The lala.gg
API response schema inside ``job`` is not verified, so callers must not infer a
job id unless the adapter can prove it is an explicit scalar value.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import ceil
from typing import Any, Mapping, Optional

import requests


LALA_API_URL = "https://lala.gg/modules/addons/lightsailIpChange/api.php"


class ProviderError(RuntimeError):
    def __init__(self, message: str, *, kind: str = "error", retry_after: Optional[int] = None):
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after


@dataclass(frozen=True)
class ProviderResponse:
    ok: bool
    status_code: int
    body: Any
    retry_after: Optional[int] = None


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
            "User-Agent": "RelayManager-IPChange/8.9.9.90",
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
        except (ValueError, TypeError):
            return None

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
            raise ProviderError("provider timeout", kind="timeout") from exc
        except requests.RequestException as exc:
            raise ProviderError("provider network error", kind="network") from exc

        retry_after = self._retry_after(response)
        if response.status_code == 429:
            raise ProviderError("provider rate limited", kind="rate_limited", retry_after=retry_after)
        if response.status_code in (401, 403):
            raise ProviderError("provider token rejected", kind="invalid_token")
        if response.status_code >= 500:
            raise ProviderError("provider unavailable", kind="temporary", retry_after=retry_after)
        if response.status_code >= 400:
            raise ProviderError("provider request rejected", kind="rejected")
        if not 200 <= response.status_code < 300:
            raise ProviderError("provider returned an unexpected HTTP status", kind="temporary")
        body = self._body(response)
        return ProviderResponse(isinstance(body, dict) and body.get("ok") is True,
                                response.status_code, body, retry_after)

    def request_change(self, token: str, idempotency_key: str, timeout: float = 8.0) -> ProviderResponse:
        return self._call("POST", token, key=idempotency_key, timeout=timeout,
                          payload={"acknowledge_downtime": True})

    def get_job(self, token: str, job_id: str, timeout: float = 8.0) -> ProviderResponse:
        return self._call("GET", token, job_id=job_id, timeout=timeout)


def new_idempotency_key() -> str:
    return str(uuid.uuid4())


def explicit_scalar_job_id(body: Any) -> Optional[str]:
    """Return only an explicit string or integer job value.

    A nested object is not traversed because the provider's actual ``job``
    schema has not been verified.  Such responses remain NEEDS_VERIFICATION.
    """
    if not isinstance(body, dict):
        return None
    job = body.get("job")
    if type(job) in (str, int) and str(job).strip():
        value = str(job).strip()
        if len(value) <= 256 and all(char.isprintable() for char in value):
            return value
    return None
