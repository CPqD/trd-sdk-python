"""What both clients share: request building, error reading and the retry policy. The
clients only do the I/O."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import random
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import IO, Any

import httpx

from cpqd.trd.sdk.auth import StaticToken, TokenProvider
from cpqd.trd.sdk.exceptions import (
    TRDAPIError,
    TRDAuthError,
    TRDConflictError,
    TRDJobNotCompletedError,
    TRDNotFoundError,
    TRDOverloadedError,
    TRDPayloadTooLargeError,
    TRDPermissionError,
    TRDRateLimitError,
    TRDValidationError,
)
from cpqd.trd.sdk.models import Job

# Pauses for retries and polling; replaced in tests.
sleep: Callable[[float], None] = time.sleep
async_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

INVALID_TOKEN = "Invalid token"
MISSING_TOKEN = "Request doesn't have the authorization token"
# Secrets shorter than this are only masked where they appear as a whole value: masking
# them inside text would mangle the message (a header value "1").
MIN_SECRET_IN_TEXT = 8
RETRY_STATUS = frozenset({429, 502, 503, 504})
IDEMPOTENT = frozenset({"GET", "DELETE"})
# 503 of the webhook endpoint routes when the API has no master key for the signing
# secrets: a server configuration problem, not overload.
SIGNING_NOT_CONFIGURED = "webhook signing not configured"


# --- requests ---------------------------------------------------------------------


@dataclass(frozen=True)
class RequestSpec:
    method: str
    path: str
    params: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    json: Any = field(default=None, repr=False)
    data: dict[str, Any] = field(default_factory=dict, repr=False)
    files: dict[str, Any] = field(default_factory=dict, repr=False)

    def kwargs(self) -> dict[str, Any]:
        out: dict[str, Any] = {"params": self.params or None, "headers": self.headers or None}
        if self.json is not None:
            out["json"] = self.json
        if self.files:
            out["files"] = self.files
            out["data"] = self.data
        return out


def _tag(tag: str | None) -> dict[str, Any]:
    return {"tag": tag} if tag is not None else {}


def _seekable(file: object) -> bool:
    seekable = getattr(file, "seekable", None)
    try:
        return bool(seekable()) if seekable is not None else False
    except (OSError, ValueError):
        return False


def _md5(file: bytes | IO[bytes]) -> str:
    if isinstance(file, bytes):
        return hashlib.md5(file, usedforsecurity=False).hexdigest()
    if not _seekable(file):
        raise ValueError("content_md5=True needs bytes or a seekable file")
    start = file.tell()
    digest = hashlib.md5(usedforsecurity=False)
    for chunk in iter(lambda: file.read(1 << 20), b""):
        digest.update(chunk)
    file.seek(start)
    return digest.hexdigest()


def build_create_multipart(
    *,
    file: bytes | IO[bytes],
    filename: str | None,
    config: Mapping[str, Any] | None,
    tag: str | None,
    callback_urls: list[str] | None,
    content_md5: bool | str | None,
) -> RequestSpec:
    """`POST /job/create` with the file in the multipart field `upload_file`, the config
    as JSON in the `config` field and the tag in the query string. `content_md5=True`
    computes the MD5 (hex digest, which is what the API compares)."""
    if filename is None:
        name = getattr(file, "name", None)
        filename = str(name).rsplit("/", 1)[-1] if name else "audio"
    data: dict[str, Any] = {}
    if config is not None:
        data["config"] = json.dumps(config, ensure_ascii=False)
    if callback_urls:
        data["callback_urls"] = list(callback_urls)
    headers: dict[str, str] = {}
    if content_md5 is True:
        headers["Content-MD5"] = _md5(file)
    elif content_md5:
        headers["Content-MD5"] = content_md5
    return RequestSpec(
        "POST",
        "/job/create",
        params=_tag(tag),
        headers=headers,
        data=data,
        files={"upload_file": (filename, file)},
    )


def build_create_json(
    *,
    url: str,
    config: Mapping[str, Any] | None,
    tag: str | None,
    callback_urls: list[str] | None,
    auth_headers: Mapping[str, str] | None,
    content_md5: bool | str | None = None,
) -> RequestSpec:
    """`POST /job/create` with the audio by URL (JSON body). A `content_md5` (hex
    digest) goes in the `Content-MD5` header, as in the upload: the API checks it
    against the file it downloads. `content_md5=True` is an error here: the SDK does
    not have the file to hash."""
    if content_md5 is True:
        raise ValueError("content_md5=True needs the file; with url, pass the hex MD5 of the audio")
    body: dict[str, Any] = {"url": url}
    if config is not None:
        body["config"] = dict(config)
    if callback_urls:
        body["callback_urls"] = list(callback_urls)
    if auth_headers:
        body["auth_headers"] = dict(auth_headers)
    headers = {"Content-MD5": content_md5} if content_md5 else {}
    return RequestSpec("POST", "/job/create", params=_tag(tag), headers=headers, json=body)


def build_webhook_validate(
    url: str,
    *,
    token: str | None,
    crt: str | None,
    timeout: float | None,
    retries: int | None,
) -> RequestSpec:
    """`/webhook/validate`: GET without token or certificate; POST with them in the body."""
    params: dict[str, Any] = {"url": url}
    if timeout is not None:
        params["timeout"] = timeout
    if retries is not None:
        params["retries"] = retries
    body = {k: v for k, v in (("token", token), ("crt", crt)) if v is not None}
    if not body:
        return RequestSpec("GET", "/webhook/validate", params=params)
    return RequestSpec("POST", "/webhook/validate", params=params, json=body)


# --- errors -----------------------------------------------------------------------


def _body(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return response.text


def _message(body: Any) -> str:
    if isinstance(body, dict):
        detail = body.get("detail") or body.get("message")
        if isinstance(detail, str):
            return detail
        if isinstance(detail, list):
            return "; ".join(
                str(item.get("msg", item)) if isinstance(item, dict) else str(item)
                for item in detail
            )
        if detail is not None:
            return str(detail)
    return str(body)[:500]


def retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    try:
        return max(0.0, float(value)) if value is not None else None
    except ValueError:
        return None  # HTTP date: fall back to the backoff


def is_token_rejected(response: httpx.Response) -> bool:
    """401, or 403 "Invalid token" (how the TRD API rejects a missing, invalid or
    expired token)."""
    if response.status_code == 401:
        return True
    if response.status_code != 403:
        return False
    body = _body(response)
    return isinstance(body, dict) and body.get("detail") == INVALID_TOKEN


_BY_STATUS: dict[int, type[TRDAPIError]] = {
    401: TRDAuthError,
    404: TRDNotFoundError,
    409: TRDConflictError,
    413: TRDPayloadTooLargeError,
    422: TRDValidationError,
}


def error_from_response(response: httpx.Response) -> TRDAPIError:
    status = response.status_code
    body = _body(response)
    message = _message(body)
    if status == 503 and message == SIGNING_NOT_CONFIGURED:
        return TRDAPIError(status, message, body)
    if status in (429, 503):
        kind = TRDRateLimitError if status == 429 else TRDOverloadedError
        return kind(status, message, body, retry_after(response))
    if status == 403:
        rejected = is_token_rejected(response) or message == MISSING_TOKEN
        kind = TRDAuthError if rejected else TRDPermissionError
        return kind(status, message, body)
    return _BY_STATUS.get(status, TRDAPIError)(status, message, body)


# --- retries ----------------------------------------------------------------------


def is_delete_conflict(method: str, response: httpx.Response | None) -> bool:
    """409 to a DELETE: the job's billing record is still pending."""
    return response is not None and response.status_code == 409 and method.upper() == "DELETE"


@dataclass(frozen=True)
class RetryPolicy:
    """How long to wait before retrying a request, or None to not retry.

    Only GET and DELETE are retried (never POST: creating a job twice would bill
    twice), on network errors, 429, 502, 503 and 504, up to `retries` times. The
    response `Retry-After` takes precedence over the backoff (capped by
    `max_retry_after`).

    A 409 to a DELETE (job billing pending) has its own budget, independent from
    `retries`: it is retried while the total wait for 409s stays within
    `delete_conflict_timeout` seconds (0 disables it). Each of those waits is at least
    `base`, so a `Retry-After: 0` does not turn into a busy loop."""

    retries: int = 3
    base: float = 0.5
    cap: float = 8.0
    max_retry_after: float = 60.0
    delete_conflict_timeout: float = 30.0
    jitter: Callable[[], float] = field(default=lambda: random.uniform(0.5, 1.0), repr=False)

    def wait(
        self,
        method: str,
        attempt: int,
        *,
        response: httpx.Response | None = None,
        error: Exception | None = None,
        conflict_waited: float = 0.0,
    ) -> float | None:
        """`attempt` counts the earlier retries of the same kind: DELETE 409s for a
        DELETE 409 (with `conflict_waited`, the seconds already waited for them), the
        others otherwise."""
        if error is None and is_delete_conflict(method, response):
            assert response is not None
            return self._conflict_wait(attempt, conflict_waited, response)
        if attempt >= self.retries or method.upper() not in IDEMPOTENT:
            return None
        if error is not None:
            if not isinstance(error, httpx.TransportError):
                return None
        elif response is not None:
            if response.status_code not in RETRY_STATUS:
                return None
            after = retry_after(response)
            if after is not None:
                return min(after, self.max_retry_after)
        else:
            return None
        return self._backoff(attempt)

    def _backoff(self, attempt: int) -> float:
        return min(self.cap, self.base * 2**attempt) * self.jitter()

    def _conflict_wait(self, attempt: int, waited: float, response: httpx.Response) -> float | None:
        if self.delete_conflict_timeout <= 0:
            return None
        after = retry_after(response)
        wait = min(after, self.max_retry_after) if after is not None else self._backoff(attempt)
        wait = max(wait, self.base)
        if waited + wait > self.delete_conflict_timeout:
            return None
        return wait


@dataclass
class Retrying:
    """Retry state of one request: counts the retries of each kind and the time
    waited for DELETE 409s."""

    policy: RetryPolicy
    attempt: int = 0
    conflicts: int = 0
    conflict_waited: float = 0.0

    def next(
        self,
        method: str,
        *,
        response: httpx.Response | None = None,
        error: Exception | None = None,
    ) -> float | None:
        """The wait before the next attempt (already counted), or None to give up."""
        if error is None and is_delete_conflict(method, response):
            wait = self.policy.wait(
                method, self.conflicts, response=response, conflict_waited=self.conflict_waited
            )
            if wait is not None:
                self.conflicts += 1
                self.conflict_waited += wait
            return wait
        wait = self.policy.wait(method, self.attempt, response=response, error=error)
        if wait is not None:
            self.attempt += 1
        return wait


# --- authentication ---------------------------------------------------------------

TOKEN_ENV = "TRD_TOKEN"


def resolve_auth(token: str | None, auth: TokenProvider | None) -> TokenProvider | None:
    """The client's provider: `token` or `auth` (one or the other); with neither, the
    TRD_TOKEN environment variable; without it, none (only the open routes answer)."""
    if token is not None and auth is not None:
        raise ValueError("pass token or auth, not both")
    if auth is not None:
        return auth
    token = token if token is not None else os.environ.get(TOKEN_ENV) or None
    return StaticToken(token) if token else None


def authorization_header(provider: TokenProvider | None) -> dict[str, str]:
    return bearer(provider.get_token() if provider is not None else None)


def bearer(token: str | None) -> dict[str, str]:
    if token is None:
        return {}
    if not token.lower().startswith("bearer "):
        token = f"Bearer {token}"
    return {"Authorization": token}


# --- operations (request building shared by both clients) ------------------------


def spec_status(job_id: str) -> RequestSpec:
    return RequestSpec("GET", f"/job/status/{job_id}")


def spec_result(job_id: str, *, csv: bool = False) -> RequestSpec:
    return RequestSpec("GET", f"/job/result/{job_id}", params={"format": "csv"} if csv else {})


def spec_stop(job_id: str) -> RequestSpec:
    return RequestSpec("POST", f"/job/stop/{job_id}")


def spec_retry(job_id: str) -> RequestSpec:
    return RequestSpec("POST", f"/job/retry/{job_id}")


def spec_delete(job_id: str) -> RequestSpec:
    return RequestSpec("DELETE", f"/job/{job_id}")


def spec_list(*, tag: str | None, page: int, limit: int) -> RequestSpec:
    return RequestSpec("GET", "/job", params={**_tag(tag), "page": page, "limit": limit})


def _as_list(value: Any) -> list[str] | None:
    if value is None:
        return None
    items = [value] if isinstance(value, str) else list(value)
    return [str(item) for item in items]


def spec_query(
    *,
    tag: str | Iterable[str] | None = None,
    filename: str | Iterable[str] | None = None,
    status: str | Iterable[str] | None = None,
    projection: str | Iterable[str] | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    page: int = 1,
    limit: int = 100,
    result: bool = False,
) -> RequestSpec:
    """`GET /query/job`: list filters (tag, filename, status, projection) and ISO 8601
    dates."""
    params: dict[str, Any] = {"page": page, "limit": limit}
    for name, value in (
        ("tag", tag),
        ("filename", filename),
        ("status", status),
        ("projection", projection),
    ):
        items = _as_list(value)
        if items:
            params[name] = items
    for name, value in (("start_date", start_date), ("end_date", end_date)):
        if value is not None:
            params[name] = value.isoformat()
    if result:
        params["result"] = "true"
    return RequestSpec("GET", "/query/job", params=params)


def spec_webhook_test(url: str) -> RequestSpec:
    return RequestSpec("POST", "/webhook/test", params={"url": url})


ENDPOINTS = "/webhook/endpoints"


def spec_webhook_endpoint_create(url: str, *, token: str | None, crt: str | None) -> RequestSpec:
    body = {k: v for k, v in (("url", url), ("token", token), ("crt", crt)) if v is not None}
    return RequestSpec("POST", ENDPOINTS, json=body)


def spec_webhook_endpoints() -> RequestSpec:
    return RequestSpec("GET", ENDPOINTS)


def spec_webhook_endpoint(endpoint_id: str) -> RequestSpec:
    return RequestSpec("GET", f"{ENDPOINTS}/{endpoint_id}")


def spec_webhook_endpoint_delete(endpoint_id: str) -> RequestSpec:
    return RequestSpec("DELETE", f"{ENDPOINTS}/{endpoint_id}")


def spec_webhook_secret_rotate(
    endpoint_id: str, *, expire_previous_after: float | timedelta | None
) -> RequestSpec:
    """Body only with `expire_previous_after` (whole seconds, rounded up; the API
    accepts 0 to 604800 and defaults to 24 h)."""
    path = f"{ENDPOINTS}/{endpoint_id}/secret/rotate"
    if expire_previous_after is None:
        return RequestSpec("POST", path)
    if isinstance(expire_previous_after, timedelta):
        expire_previous_after = expire_previous_after.total_seconds()
    return RequestSpec(
        "POST", path, json={"expire_previous_after": math.ceil(expire_previous_after)}
    )


def spec_webhook_endpoint_test(endpoint_id: str) -> RequestSpec:
    return RequestSpec("POST", f"{ENDPOINTS}/{endpoint_id}/test")


def check_result(job_id: str, response: httpx.Response) -> None:
    """With V3_COMPATIBILITY_API on, the result of an unfinished job comes as a 201
    with a message, not as a result."""
    if response.status_code == 201:
        raise TRDJobNotCompletedError(job_id, "NOT_COMPLETED", _message(_body(response)))


def not_completed(job: Job) -> TRDJobNotCompletedError:
    return TRDJobNotCompletedError(
        job.id, str(job.status), job.failure_reason or None, job.failure_code
    )


@dataclass
class Poll:
    """Polling intervals: start at 1 s and double up to `poll_interval`, never past the
    deadline."""

    deadline: float
    poll_interval: float
    interval: float = 1.0

    def next(self, now: float) -> float | None:
        remaining = self.deadline - now
        if remaining <= 0:
            return None
        wait = min(self.interval, self.poll_interval, remaining)
        self.interval = min(self.interval * 2, self.poll_interval)
        return wait


# --- sending: what both clients do around the I/O ---------------------------------


def request_kwargs(spec: RequestSpec, token: str | None) -> dict[str, Any]:
    kwargs = spec.kwargs()
    kwargs["headers"] = {**bearer(token), **spec.headers}
    return kwargs


def rewind(spec: RequestSpec) -> Callable[[], bool]:
    """To resend an upload (renewed token): rewind the open files to where they were.
    The returned function says whether the request can be sent again (False for a
    stream that cannot seek, such as a pipe)."""
    files = [f for _, f in spec.files.values() if not isinstance(f, bytes)]
    if not all(_seekable(f) for f in files):
        return lambda: False
    positions = [(f, f.tell()) for f in files]

    def back() -> bool:
        for f, position in positions:
            f.seek(position)
        return True

    return back


def past_deadline(now: float, wait: float, deadline: float | None) -> bool:
    return deadline is not None and now + wait > deadline


def scrub(error: TRDAPIError, secrets: Iterable[str]) -> TRDAPIError:
    """Remove from the exception secret values the API may have echoed (e.g.
    `auth_headers` in the `input` of a 422)."""
    values = [s for s in secrets if s]
    if not values:
        return error

    def clean(value: Any) -> Any:
        if isinstance(value, str):
            if value in values:
                return "***"
            for secret in values:
                if len(secret) >= MIN_SECRET_IN_TEXT:
                    value = value.replace(secret, "***")
            return value
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return value

    error.body = clean(error.body)
    error.message = clean(error.message)
    error.args = tuple(clean(a) for a in error.args)
    return error
