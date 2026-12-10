"""SDK exceptions. All derive from `TRDError`; API error responses derive from
`TRDAPIError` (with `status_code`, `message` and the response body in `body`)."""

from __future__ import annotations

from typing import Any


class TRDError(Exception):
    """Base of every SDK error."""


class TRDAPIError(TRDError):
    def __init__(self, status_code: int, message: str, body: Any = None) -> None:
        super().__init__(f"{status_code}: {message}")
        self.status_code = status_code
        self.message = message
        self.body = body


class TRDAuthError(TRDAPIError):
    """Token rejected (401, or 403 "Invalid token"): missing, invalid or expired."""


class TRDPermissionError(TRDAPIError):
    """403 due to license permissions (feature disabled, invalid license)."""


class TRDNotFoundError(TRDAPIError):
    """404."""


class TRDConflictError(TRDAPIError):
    """409 (e.g. deleting a job whose billing record is still pending)."""


class TRDPayloadTooLargeError(TRDAPIError):
    """413: file too large or the license minutes limit."""


class TRDValidationError(TRDAPIError):
    """422: request rejected by the API validation; details in `errors`."""

    @property
    def errors(self) -> list[dict[str, Any]]:
        detail = self.body.get("detail") if isinstance(self.body, dict) else None
        return detail if isinstance(detail, list) else []


class _RetryAfter(TRDAPIError):
    def __init__(
        self, status_code: int, message: str, body: Any = None, retry_after: float | None = None
    ) -> None:
        super().__init__(status_code, message, body)
        self.retry_after = retry_after


class TRDRateLimitError(_RetryAfter):
    """429: rate limited; `retry_after` in seconds when the API sends it."""


class TRDOverloadedError(_RetryAfter):
    """503: the API refused the request due to overload (queue full); `retry_after` in
    seconds."""


class TRDConnectionError(TRDError):
    """Network failure after the retries."""


class TRDTimeoutError(TRDError):
    """`wait_for_result` ran out of time."""

    def __init__(self, job_id: str, timeout: float) -> None:
        super().__init__(f"job {job_id} did not finish within {timeout} s")
        self.job_id = job_id
        self.timeout = timeout


class TRDJobNotCompletedError(TRDError):
    """The job ended without completing (FAILED, STOPPED, DELETED) or has not finished."""

    def __init__(
        self,
        job_id: str,
        status: str,
        failure_reason: str | None = None,
        failure_code: str | None = None,
    ) -> None:
        detail = f": {failure_reason}" if failure_reason else ""
        super().__init__(f"job {job_id} {status}{detail}")
        self.job_id = job_id
        self.status = status
        self.failure_reason = failure_reason
        self.failure_code = failure_code


class TRDWebhookTokenError(TRDError):
    """The token in the webhook body does not match the expected one."""


class TRDWebhookSignatureError(TRDError):
    """The webhook signature (Standard Webhooks headers) is missing, malformed, does
    not match the secret, or its timestamp is outside the tolerance."""
