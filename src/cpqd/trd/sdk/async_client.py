"""Asynchronous client for the TRD API v3 (asyncio): the same surface as
`TranscriptionClient`, with `async` methods."""

from __future__ import annotations

import asyncio
import ssl
import time
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from datetime import datetime, timedelta
from types import TracebackType
from typing import IO, Any

import httpx

from cpqd.trd.sdk import _base
from cpqd.trd.sdk._base import RequestSpec
from cpqd.trd.sdk.auth import TokenProvider
from cpqd.trd.sdk.exceptions import TRDConnectionError, TRDTimeoutError
from cpqd.trd.sdk.models import (
    FINAL_STATUSES,
    CreatedJob,
    Job,
    JobPage,
    JobResult,
    JobStatus,
    JobStatusResult,
    ResultPage,
    WebhookEndpoint,
    WebhookEndpointCreated,
    WebhookSecretRotated,
    WebhookTestResult,
    WebhookValidateResult,
)


class AsyncTranscriptionClient:
    """Asynchronous client for the TRD API v3.

    `base_url` includes the v3 prefix (e.g. ``https://trd.example.com/trd/v3``). The token
    comes from `token`, from `auth` (a `TokenProvider`) or from the TRD_TOKEN
    environment variable. `retries` applies to reads and deletes; job creation is never
    retried by the SDK. `delete_conflict_timeout` is how long, in seconds, `delete_job`
    keeps retrying while the job's billing record is pending (409; 0 disables it)."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        auth: TokenProvider | None = None,
        timeout: float = 30.0,
        verify: bool | str | ssl.SSLContext = True,
        retries: int = 3,
        delete_conflict_timeout: float = 30.0,
        http_client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._auth = _base.resolve_auth(token, auth)
        self._retry = _base.RetryPolicy(
            retries=retries, delete_conflict_timeout=delete_conflict_timeout
        )
        self._clock = clock
        self._base_url = base_url.rstrip("/")
        # a client passed in belongs to the caller: used as is, never closed here
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=timeout, verify=verify)

    def __repr__(self) -> str:
        return f"AsyncTranscriptionClient(base_url={self._base_url!r})"

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> AsyncTranscriptionClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    # --- sending ------------------------------------------------------------------

    async def _token(self) -> str | None:
        """The token; a renewal (blocking, in the SL provider) runs off the event loop,
        a cached token is read directly."""
        if self._auth is None:
            return None
        needs_refresh = getattr(self._auth, "needs_refresh", None)
        if needs_refresh is not None and needs_refresh():
            return await asyncio.to_thread(self._auth.get_token)
        return self._auth.get_token()

    async def _send(
        self, spec: RequestSpec, secrets: Iterable[str] = (), deadline: float | None = None
    ) -> httpx.Response:
        """Send with retries (never sleeping past `deadline`) and one token renewal."""
        retrying, renewed = _base.Retrying(self._retry), False
        rewind = _base.rewind(spec)
        while True:
            token = await self._token()
            try:
                response = await self._http.request(
                    spec.method, self._base_url + spec.path, **_base.request_kwargs(spec, token)
                )
            except httpx.TransportError as exc:
                wait = retrying.next(spec.method, error=exc)
                if wait is None or _base.past_deadline(self._clock(), wait, deadline):
                    raise TRDConnectionError(f"{spec.method} {spec.path}: {exc}") from None
                await _base.async_sleep(wait)
                continue
            if response.is_success:
                return response
            if (
                self._auth is not None
                and token is not None
                and not renewed
                and _base.is_token_rejected(response)
                and rewind()
            ):
                await asyncio.to_thread(self._auth.invalidate, token)
                renewed = True
                if await self._token() != token:
                    continue  # renewed: send again
                # the provider cannot renew (e.g. StaticToken): resending would fail again
            wait = retrying.next(spec.method, response=response)
            if wait is None or _base.past_deadline(self._clock(), wait, deadline):
                raise _base.scrub(_base.error_from_response(response), secrets)
            await _base.async_sleep(wait)

    # --- jobs ---------------------------------------------------------------------

    async def create_job(
        self,
        *,
        file: bytes | IO[bytes] | None = None,
        filename: str | None = None,
        url: str | None = None,
        config: Mapping[str, Any] | None = None,
        tag: str | None = None,
        callback_urls: list[str] | None = None,
        auth_headers: Mapping[str, str] | None = None,
        content_md5: bool | str | None = None,
    ) -> Job:
        """Create a job from a file (`file`, multipart upload) or from the audio URL
        (`url`, downloaded by the API; `auth_headers` go with the download). Never
        retried by the SDK: a 429 or 503 is raised with `retry_after`.

        `content_md5` (hex digest) is checked by the API against the uploaded or
        downloaded file. `content_md5=True` computes it from `file` (bytes or a seekable
        file); with `url` it raises `ValueError`: pass the hex MD5 instead."""
        if (file is None) == (url is None):
            raise ValueError("pass exactly one of file or url")
        if file is not None:
            spec = _base.build_create_multipart(
                file=file,
                filename=filename,
                config=config,
                tag=tag,
                callback_urls=callback_urls,
                content_md5=content_md5,
            )
        else:
            assert url is not None
            spec = _base.build_create_json(
                url=url,
                config=config,
                tag=tag,
                callback_urls=callback_urls,
                auth_headers=auth_headers,
                content_md5=content_md5,
            )
        secrets = list((auth_headers or {}).values())
        response = await self._send(spec, secrets)
        return CreatedJob.model_validate(response.json()).job

    async def get_status(self, job_id: str) -> JobStatusResult:
        return JobStatusResult.model_validate((await self._send(_base.spec_status(job_id))).json())

    async def get_result(self, job_id: str) -> JobResult:
        response = await self._send(_base.spec_result(job_id))
        _base.check_result(job_id, response)
        return JobResult.model_validate(response.json())

    async def get_result_csv(self, job_id: str) -> str:
        return (await self._send(_base.spec_result(job_id, csv=True))).text

    async def stop_job(self, job_id: str) -> Job:
        return JobStatusResult.model_validate(
            (await self._send(_base.spec_stop(job_id))).json()
        ).job

    async def retry_job(self, job_id: str) -> Job:
        return JobStatusResult.model_validate(
            (await self._send(_base.spec_retry(job_id))).json()
        ).job

    async def delete_job(self, job_id: str) -> Job:
        """Delete the job. While the job's billing record is pending the API answers
        409 (with `Retry-After`); the SDK retries it on its own for up to
        `delete_conflict_timeout` seconds of waiting (client parameter, default 30),
        independently from `retries`, and then raises `TRDConflictError`."""
        return JobStatusResult.model_validate(
            (await self._send(_base.spec_delete(job_id))).json()
        ).job

    async def list_jobs(
        self, *, tag: str | None = None, page: int = 1, limit: int = 100
    ) -> JobPage:
        spec = _base.spec_list(tag=tag, page=page, limit=limit)
        return JobPage.model_validate((await self._send(spec)).json())

    async def iter_jobs(self, *, tag: str | None = None, limit: int = 100) -> AsyncIterator[Job]:
        """Every job of the license, page by page."""
        page = 1
        while True:
            results = (await self.list_jobs(tag=tag, page=page, limit=limit)).results
            for item in results:
                yield item.job
            if len(results) < limit:
                return
            page += 1

    async def query_jobs(
        self,
        *,
        tag: str | Iterable[str] | None = None,
        filename: str | Iterable[str] | None = None,
        status: str | Iterable[str] | None = None,
        projection: str | Iterable[str] | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        page: int = 1,
        limit: int = 100,
    ) -> JobPage:
        """`GET /query/job`: status of the jobs matching the filters."""
        spec = _base.spec_query(
            tag=tag,
            filename=filename,
            status=status,
            projection=projection,
            start_date=start_date,
            end_date=end_date,
            page=page,
            limit=limit,
        )
        return JobPage.model_validate((await self._send(spec)).json())

    async def query_results(
        self,
        *,
        tag: str | Iterable[str] | None = None,
        filename: str | Iterable[str] | None = None,
        status: str | Iterable[str] | None = None,
        projection: str | Iterable[str] | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        page: int = 1,
        limit: int = 100,
    ) -> ResultPage:
        """`GET /query/job?result=true`: results (with the segments)."""
        spec = _base.spec_query(
            tag=tag,
            filename=filename,
            status=status,
            projection=projection,
            start_date=start_date,
            end_date=end_date,
            page=page,
            limit=limit,
            result=True,
        )
        return ResultPage.model_validate((await self._send(spec)).json())

    async def wait_for_result(
        self, job_id: str, *, timeout: float = 600.0, poll_interval: float = 5.0
    ) -> JobResult:
        """Poll the status until the job ends and return the result. A FAILED, STOPPED
        or DELETED job raises `TRDJobNotCompletedError`; running out of time raises
        `TRDTimeoutError`."""
        deadline = self._clock() + timeout
        poll = _base.Poll(deadline=deadline, poll_interval=poll_interval)
        while True:
            spec = _base.spec_status(job_id)
            response = await self._send(spec, deadline=deadline)
            job = JobStatusResult.model_validate(response.json()).job
            if job.status in FINAL_STATUSES:
                if job.status is JobStatus.COMPLETED:
                    return await self.get_result(job_id)
                raise _base.not_completed(job)
            wait = poll.next(self._clock())
            if wait is None:
                raise TRDTimeoutError(job_id, timeout)
            await _base.async_sleep(wait)

    # --- webhook ------------------------------------------------------------------

    async def webhook_validate(
        self,
        url: str,
        *,
        token: str | None = None,
        crt: str | None = None,
        timeout: float | None = None,
        retries: int | None = None,
    ) -> WebhookValidateResult:
        """Check that the API reaches `url` and register the token (sent in the webhook
        body) and the self-signed certificate of the client's server."""
        spec = _base.build_webhook_validate(
            url, token=token, crt=crt, timeout=timeout, retries=retries
        )
        response = await self._send(spec, [token or "", crt or ""])
        return WebhookValidateResult.model_validate(response.json())

    async def webhook_test(self, url: str) -> WebhookTestResult:
        """Test delivery of a sample result to `url` (not available on TRD 3.14, which
        answers 404)."""
        return WebhookTestResult.model_validate(
            (await self._send(_base.spec_webhook_test(url))).json()
        )

    # --- webhook endpoints (signed webhooks) -----------------------------------------

    async def webhook_endpoint_create(
        self, url: str, *, token: str | None = None, crt: str | None = None
    ) -> WebhookEndpointCreated:
        """Register the webhook endpoint of `url` (per license and `host:port`) and
        generate its signing secret (`whsec_...`), returned **only here**: store it.
        From then on every delivery carries the Standard Webhooks headers (check them
        with `parse_webhook(..., secret=...)`). An endpoint that already has a secret
        raises `TRDConflictError` (use `webhook_secret_rotate`). Never retried."""
        spec = _base.spec_webhook_endpoint_create(url, token=token, crt=crt)
        response = await self._send(spec, [token or "", crt or ""])
        return WebhookEndpointCreated.model_validate(response.json())

    async def webhook_endpoints(self) -> list[WebhookEndpoint]:
        """The license's webhook endpoints (never the secret, token or certificate)."""
        response = await self._send(_base.spec_webhook_endpoints())
        return [WebhookEndpoint.model_validate(item) for item in response.json()]

    async def webhook_endpoint(self, endpoint_id: str) -> WebhookEndpoint:
        response = await self._send(_base.spec_webhook_endpoint(endpoint_id))
        return WebhookEndpoint.model_validate(response.json())

    async def webhook_endpoint_delete(self, endpoint_id: str) -> None:
        """Delete the endpoint (token, certificate and secrets): later deliveries go
        unsigned and without token."""
        await self._send(_base.spec_webhook_endpoint_delete(endpoint_id))

    async def webhook_secret_rotate(
        self,
        endpoint_id: str,
        *,
        expire_previous_after: float | timedelta | None = None,
    ) -> WebhookSecretRotated:
        """Generate a new signing secret (returned only here). The previous one keeps
        signing for `expire_previous_after` (seconds or `timedelta`; API default 24 h,
        at most 7 days; 0 for a leaked secret). Never retried."""
        spec = _base.spec_webhook_secret_rotate(
            endpoint_id, expire_previous_after=expire_previous_after
        )
        return WebhookSecretRotated.model_validate((await self._send(spec)).json())

    async def webhook_endpoint_test(self, endpoint_id: str) -> WebhookTestResult:
        """Like `webhook_test`, by endpoint id: the sample delivery is signed."""
        spec = _base.spec_webhook_endpoint_test(endpoint_id)
        return WebhookTestResult.model_validate((await self._send(spec)).json())
