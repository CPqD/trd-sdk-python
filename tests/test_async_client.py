import asyncio
import io
import json

import httpx
import pytest

from cpqd.trd.sdk import (
    AsyncTranscriptionClient,
    JobResult,
    JobStatus,
    TRDAuthError,
    TRDConflictError,
    TRDConnectionError,
    TRDJobNotCompletedError,
    TRDOverloadedError,
    TRDPermissionError,
    TRDTimeoutError,
    TRDValidationError,
)
from tests.conftest import BASE_URL, Recorder, mock_async_http, respond

JOB_ID = "6b1a094a665a769ad1d82521"


class Clock:
    def __init__(self):
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> Clock:
    c = Clock()
    monkeypatch.setattr("cpqd.trd.sdk._base.async_sleep", c.sleep)
    return c


def client_for(handler, clock=None, **kw) -> AsyncTranscriptionClient:
    kw.setdefault("token", "tok")
    if clock is not None:
        kw["clock"] = clock
    return AsyncTranscriptionClient(BASE_URL, http_client=mock_async_http(handler), **kw)


def status_body(status: str, **job) -> dict:
    return {"job": {"id": JOB_ID, "status": status, **job}}


async def test_create_job_upload():
    rec = Recorder(respond("create_upload"))
    async with client_for(rec) as client:
        job = await client.create_job(file=io.BytesIO(b"RIFF"), filename="a.wav", tag="t-1")
    assert job.status is JobStatus.QUEUED
    request = rec.requests[0]
    assert request.url.path == "/trd/v3/job/create"
    assert request.url.params["tag"] == "t-1"
    assert request.headers["Authorization"] == "Bearer tok"
    assert b'name="upload_file"; filename="a.wav"' in request.read()


async def test_create_job_by_url_keeps_secret_out_of_error():
    echoed = {"detail": [{"loc": ["body"], "msg": "x", "input": {"K": "secret-x"}}]}
    rec = Recorder(httpx.Response(422, json=echoed))
    async with client_for(rec) as client:
        with pytest.raises(TRDValidationError) as exc:
            await client.create_job(url="https://a.example/x.wav", auth_headers={"K": "secret-x"})
    assert "secret-x" not in json.dumps(exc.value.body)
    assert json.loads(rec.requests[0].read())["url"] == "https://a.example/x.wav"


async def test_create_is_not_retried(clock):
    rec = Recorder(httpx.Response(503, json={"message": "full"}, headers={"Retry-After": "2"}))
    async with client_for(rec, clock) as client:
        with pytest.raises(TRDOverloadedError):
            await client.create_job(url="https://a.example/x.wav")
    assert len(rec.requests) == 1 and clock.slept == []


async def test_reads():
    rec = Recorder(
        respond("status_completed"),
        respond("result_completed"),
        respond("result_csv"),
        respond("stop"),
        respond("retry"),
        respond("delete_ok"),
        respond("list_page"),
        respond("query_status_page"),
        respond("query_result_page"),
        respond("webhook_validate"),
        respond("webhook_test"),
    )
    async with client_for(rec) as client:
        assert (await client.get_status(JOB_ID)).job.status is JobStatus.COMPLETED
        assert len((await client.get_result(JOB_ID)).segments) == 3
        assert (await client.get_result_csv(JOB_ID)).startswith("0;1;")
        await client.stop_job(JOB_ID)
        await client.retry_job(JOB_ID)
        await client.delete_job(JOB_ID)
        assert (await client.list_jobs(tag="t-1")).page == 1
        await client.query_jobs(tag="t-1")
        page = await client.query_results(tag="t-1")
        assert all(isinstance(r, JobResult) for r in page.results)
        assert (await client.webhook_validate("https://cb.example")).reachable is False
        assert (await client.webhook_test("https://cb.example")).delivered is True
    assert [(r.method, r.url.path) for r in rec.requests] == [
        ("GET", f"/trd/v3/job/status/{JOB_ID}"),
        ("GET", f"/trd/v3/job/result/{JOB_ID}"),
        ("GET", f"/trd/v3/job/result/{JOB_ID}"),
        ("POST", f"/trd/v3/job/stop/{JOB_ID}"),
        ("POST", f"/trd/v3/job/retry/{JOB_ID}"),
        ("DELETE", f"/trd/v3/job/{JOB_ID}"),
        ("GET", "/trd/v3/job"),
        ("GET", "/trd/v3/query/job"),
        ("GET", "/trd/v3/query/job"),
        ("GET", "/trd/v3/webhook/validate"),
        ("POST", "/trd/v3/webhook/test"),
    ]


async def test_result_201_compatibility():
    rec = Recorder(httpx.Response(201, json={"message": "in progress"}))
    async with client_for(rec) as client:
        with pytest.raises(TRDJobNotCompletedError):
            await client.get_result(JOB_ID)


async def test_delete_retries_409(clock):
    rec = Recorder(respond("delete_finishing_409"), respond("delete_ok"))
    async with client_for(rec, clock) as client:
        await client.delete_job(JOB_ID)
    assert len(rec.requests) == 2 and len(clock.slept) == 1


def finishing(retry_after="2"):
    return respond("delete_finishing_409", **{"Retry-After": retry_after})


async def test_delete_409_retried_for_the_whole_budget(clock):
    rec = Recorder(*[finishing()] * 15, respond("delete_ok"))
    async with client_for(rec, clock, retries=0) as client:
        await client.delete_job(JOB_ID)
    assert len(rec.requests) == 16
    assert clock.slept == [2.0] * 15


async def test_delete_409_gives_up_after_the_budget(clock):
    rec = Recorder(finishing())
    async with client_for(rec, clock, delete_conflict_timeout=7) as client:
        with pytest.raises(TRDConflictError):
            await client.delete_job(JOB_ID)
    assert clock.slept == [2.0, 2.0, 2.0]
    assert len(rec.requests) == 4


async def test_delete_409_budget_zero_does_not_retry(clock):
    rec = Recorder(finishing())
    async with client_for(rec, clock, delete_conflict_timeout=0) as client:
        with pytest.raises(TRDConflictError):
            await client.delete_job(JOB_ID)
    assert len(rec.requests) == 1 and clock.slept == []


async def test_create_job_by_url_with_content_md5():
    rec = Recorder(respond("create_url"))
    async with client_for(rec) as client:
        await client.create_job(url="https://audio.example/a.wav", content_md5="0123abcd")
    assert rec.requests[0].headers["Content-MD5"] == "0123abcd"


async def test_create_job_by_url_content_md5_true():
    rec = Recorder(respond("create_url"))
    async with client_for(rec) as client:
        with pytest.raises(ValueError, match="hex MD5"):
            await client.create_job(url="https://audio.example/a.wav", content_md5=True)
    assert rec.requests == []


async def test_connection_error(clock):
    def down(request):
        raise httpx.ConnectError("refused")

    async with client_for(down, clock, retries=2) as client:
        with pytest.raises(TRDConnectionError):
            await client.get_status(JOB_ID)
    assert len(clock.slept) == 2


async def test_iter_jobs():
    def page(n, count):
        results = [status_body("COMPLETED", tag=f"p{n}-{i}") for i in range(count)]
        return httpx.Response(200, json={"page": n, "limit": 2, "results": results})

    rec = Recorder(page(1, 2), page(2, 0))
    async with client_for(rec) as client:
        tags = [job.tag async for job in client.iter_jobs(limit=2)]
    assert tags == ["p1-0", "p1-1"]


async def test_wait_for_result(clock):
    rec = Recorder(
        httpx.Response(200, json=status_body("QUEUED")),
        httpx.Response(200, json=status_body("IN_PROGRESS")),
        respond("status_completed"),
        respond("result_completed"),
    )
    async with client_for(rec, clock) as client:
        result = await client.wait_for_result(JOB_ID, timeout=60, poll_interval=5)
    assert len(result.segments) == 3
    assert clock.slept == [1, 2]


@pytest.mark.parametrize("status", ["FAILED", "STOPPED", "DELETED"])
async def test_wait_final_states(status, clock):
    rec = Recorder(httpx.Response(200, json=status_body(status, failure_reason="m")))
    async with client_for(rec, clock) as client:
        with pytest.raises(TRDJobNotCompletedError) as exc:
            await client.wait_for_result(JOB_ID)
    assert exc.value.status == status


async def test_wait_timeout(clock):
    rec = Recorder(httpx.Response(200, json=status_body("IN_PROGRESS")))
    async with client_for(rec, clock) as client:
        with pytest.raises(TRDTimeoutError):
            await client.wait_for_result(JOB_ID, timeout=10, poll_interval=5)
    assert clock.now <= 10


class SlowRefreshProvider:
    """Provider with a slow, blocking renewal (like the SL one)."""

    def __init__(self):
        self.refreshes = 0
        self.token = None
        self.invalidated = 0

    def needs_refresh(self):
        return self.token is None

    def get_token(self):
        if self.token is None:
            import time

            time.sleep(0.05)  # blocking: must run off the event loop
            self.refreshes += 1
            self.token = f"tok-{self.refreshes}"
        return self.token

    def invalidate(self, token):
        self.invalidated += 1
        self.token = None


async def test_403_invalid_token_renews_once():
    provider = SlowRefreshProvider()
    rec = Recorder(respond("error_invalid_token_403"), respond("status_completed"))
    async with client_for(rec, token=None, auth=provider) as client:
        await client.get_status(JOB_ID)
    assert [r.headers["Authorization"] for r in rec.requests] == ["Bearer tok-1", "Bearer tok-2"]


async def test_403_twice_and_permission():
    provider = SlowRefreshProvider()
    rec = Recorder(respond("error_invalid_token_403"))
    async with client_for(rec, token=None, auth=provider) as client:
        with pytest.raises(TRDAuthError):
            await client.get_status(JOB_ID)
    assert len(rec.requests) == 2
    rec = Recorder(respond("error_permission_403"))
    async with client_for(rec, token=None, auth=provider) as client:
        with pytest.raises(TRDPermissionError):
            await client.get_status(JOB_ID)
    assert len(rec.requests) == 1


async def test_renewal_does_not_block_the_loop():
    """While the provider renews (blocking, 50 ms), other tasks keep running."""
    provider = SlowRefreshProvider()
    ticks = 0

    async def ticker():
        nonlocal ticks
        for _ in range(5):
            await asyncio.sleep(0.005)
            ticks += 1

    async with client_for(Recorder(respond("status_completed")), token=None, auth=provider) as c:
        await asyncio.gather(c.get_status(JOB_ID), ticker())
    assert ticks == 5
    assert provider.refreshes == 1


async def test_gather_100_jobs():
    rec = Recorder(respond("create_url"))
    async with client_for(rec) as client:
        jobs = await asyncio.gather(
            *(client.create_job(url=f"https://a.example/{i}.wav") for i in range(100))
        )
    assert len(jobs) == 100
    assert len(rec.requests) == 100
    urls = {json.loads(r.read())["url"] for r in rec.requests}
    assert len(urls) == 100


async def test_repr_without_secret():
    client = client_for(Recorder(respond("webhook_test")), token="s3cr3t")
    assert "s3cr3t" not in repr(client)
    await client.aclose()
