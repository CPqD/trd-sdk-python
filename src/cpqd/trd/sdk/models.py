"""Models of the TRD API v3 responses.

They mirror the JSON the API serves (the public contract), not its internal schemas.
They are lenient: a new field goes to `model_extra`, a null where the API sometimes
sends null becomes the model default, and an unknown status stays a plain `str`.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PrivateAttr


class JobStatus(StrEnum):
    QUEUED = "QUEUED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    STOPPED = "STOPPED"
    DELETED = "DELETED"


FINAL_STATUSES = frozenset(
    {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.STOPPED, JobStatus.DELETED}
)


def _status(value: Any) -> Any:
    try:
        return JobStatus(value)
    except ValueError:
        return value  # a status this SDK version does not know


def _list(value: Any) -> Any:
    return [] if value is None else value


def _dict(value: Any) -> Any:
    return {} if value is None else value


Status = Annotated[JobStatus | str, BeforeValidator(_status)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="allow")


class Job(_Model):
    id: str
    status: Status
    filename: str | None = None
    tag: str | None = None
    created_at: datetime | None = None
    started_at: datetime | None = None
    diarized_at: datetime | None = None
    completed_at: datetime | None = None
    callback_urls: Annotated[list[str], BeforeValidator(_list)] = []
    callback_failure_reason: str | None = None
    failure_reason: str | None = None
    failure_code: str | None = None
    config: dict[str, Any] | None = None
    media: Annotated[dict[str, Any], BeforeValidator(_dict)] = {}


class Word(_Model):
    text: str | None = None
    score: float | None = None
    start_time: float | None = None
    end_time: float | None = None


class Alternative(_Model):
    text: str | None = None
    text_recasepunc: str | None = None
    score: float | None = None
    words: Annotated[list[Word], BeforeValidator(_list)] = []
    lm: str | None = None
    language: str | None = None


class Segment(_Model):
    channel: int | None = None
    speaker: str | None = None
    start: float = 0.0
    end: float = 0.0
    status: str | None = None
    alternatives: Annotated[list[Alternative], BeforeValidator(_list)] = []
    task_results: Annotated[dict[str, Any], BeforeValidator(_dict)] = {}


class JobStatusResult(_Model):
    """Response of status, stop, retry and delete."""

    job: Job


class CreatedJob(JobStatusResult):
    """Response of job creation."""


class JobResult(_Model):
    job: Job
    segments: Annotated[list[Segment], BeforeValidator(_list)] = []
    descriptor: Any = None
    aggregate_results: Any = None


class _Page(_Model):
    page: int | None = None
    limit: int | None = None
    total: int | None = None


class JobPage(_Page):
    results: Annotated[list[JobStatusResult], BeforeValidator(_list)] = []


class ResultPage(_Page):
    results: Annotated[list[JobResult], BeforeValidator(_list)] = []


class WebhookValidateResult(_Model):
    reachable: bool


class WebhookTestResult(_Model):
    delivered: bool
    outcome: str | None = None
    status_code: int | None = None
    elapsed_ms: int | None = None


class WebhookEndpoint(_Model):
    """A registered webhook endpoint: flags only, never the secret, token or
    certificate."""

    id: str
    url: str
    signed: bool
    token_set: bool
    crt_set: bool
    created_at: datetime | None = None


class WebhookEndpointCreated(_Model):
    """Response of `webhook_endpoint_create`: the signing secret (`whsec_...`) only
    comes here."""

    id: str
    url: str
    secret: str = Field(repr=False)
    created_at: datetime | None = None


class WebhookSecretRotated(_Model):
    """Response of `webhook_secret_rotate`: the new secret (only here) and when the
    previous one stops signing."""

    secret: str = Field(repr=False)
    previous_expires_at: datetime | None = None


class WebhookPayload(JobResult):
    """Body the API posts to the webhook: the result and the registered token.

    `webhook_id` is the `webhook-id` header of a delivery checked by
    `parse_webhook(..., secret=...)` (the job id, the same on every retry: deduplicate
    by it); None when the signature was not checked. It is not a field: it never
    comes from nor goes into the JSON."""

    token: str | None = Field(default=None, repr=False)
    _webhook_id: str | None = PrivateAttr(default=None)

    @property
    def webhook_id(self) -> str | None:
        return self._webhook_id
