import io
import json
from datetime import UTC, datetime

import httpx
import pytest

from cpqd.trd.sdk import (
    JobResult,
    JobStatus,
    StaticToken,
    TranscriptionClient,
    TRDAuthError,
    TRDConflictError,
    TRDConnectionError,
    TRDJobNotCompletedError,
    TRDNotFoundError,
    TRDOverloadedError,
    TRDPermissionError,
    TRDTimeoutError,
    TRDValidationError,
)
from tests.conftest import BASE_URL, Recorder, fixture, mock_http, respond

JOB_ID = "6b1a094a665a769ad1d82521"


def client_for(handler, **kw) -> TranscriptionClient:
    kw.setdefault("token", "tok")
    return TranscriptionClient(BASE_URL, http_client=mock_http(handler), **kw)


def status_body(status: str, **job) -> dict:
    return {"job": {"id": JOB_ID, "status": status, **job}}


# --- creation ---------------------------------------------------------------------


def test_create_job_upload():
    rec = Recorder(respond("create_upload"))
    with client_for(rec) as client:
        job = client.create_job(
            file=io.BytesIO(b"RIFF"),
            filename="a.wav",
            config={"recognition": {"tasks": ["gender"]}},
            tag="my-tag",
            callback_urls=["https://cb.example/a"],
        )
    assert job.status is JobStatus.QUEUED
    [request] = rec.requests
    assert request.method == "POST"
    assert request.url.path == "/trd/v3/job/create"
    assert request.url.params["tag"] == "my-tag"
    assert request.headers["Authorization"] == "Bearer tok"
    body = request.read()
    assert b'name="upload_file"; filename="a.wav"' in body
    assert b'{"recognition": {"tasks": ["gender"]}}' in body
    assert b'name="callback_urls"' in body


def test_create_job_by_url():
    rec = Recorder(respond("create_url"))
    with client_for(rec) as client:
        client.create_job(url="https://audio.example/a.wav", auth_headers={"X-K": "v"})
    sent = json.loads(rec.requests[0].read())
    assert sent == {"url": "https://audio.example/a.wav", "auth_headers": {"X-K": "v"}}


def test_create_job_by_url_with_content_md5():
    rec = Recorder(respond("create_url"))
    with client_for(rec) as client:
        client.create_job(url="https://audio.example/a.wav", content_md5="0123abcd")
    assert rec.requests[0].headers["Content-MD5"] == "0123abcd"


def test_create_job_by_url_content_md5_true():
    rec = Recorder(respond("create_url"))
    with client_for(rec) as client, pytest.raises(ValueError, match="hex MD5"):
        client.create_job(url="https://audio.example/a.wav", content_md5=True)
    assert rec.requests == []


def test_create_job_requires_file_or_url():
    with client_for(Recorder(respond("create_url"))) as client:
        with pytest.raises(ValueError):
            client.create_job()
        with pytest.raises(ValueError):
            client.create_job(file=b"x", url="https://a")


def test_create_is_not_retried_503(no_sleep):
    rec = Recorder(
        httpx.Response(503, json={"message": "queue full"}, headers={"Retry-After": "3"})
    )
    with client_for(rec) as client, pytest.raises(TRDOverloadedError) as exc:
        client.create_job(url="https://audio.example/a.wav")
    assert exc.value.retry_after == 3.0
    assert len(rec.requests) == 1
    assert no_sleep == []


def test_auth_headers_out_of_exception():
    """The API may echo the rejected input in a 422: header values must not show up."""
    echoed = {
        "detail": [
            {
                "type": "value_error",
                "loc": ["body", "auth_headers"],
                "msg": "too many headers",
                "input": {"Authorization": "Basic customer-secret"},
            }
        ]
    }
    rec = Recorder(httpx.Response(422, json=echoed))
    with client_for(rec) as client, pytest.raises(TRDValidationError) as exc:
        client.create_job(
            url="https://audio.example/a.wav",
            auth_headers={"Authorization": "Basic customer-secret"},
        )
    error = exc.value
    assert "customer-secret" not in str(error)
    assert "customer-secret" not in repr(error.body)
    assert "customer-secret" not in json.dumps(error.errors)


# --- reads ------------------------------------------------------------------------


def test_get_status():
    rec = Recorder(respond("status_completed"))
    with client_for(rec) as client:
        status = client.get_status(JOB_ID)
    assert status.job.status is JobStatus.COMPLETED
    assert rec.requests[0].url.path == f"/trd/v3/job/status/{JOB_ID}"


def test_get_result():
    rec = Recorder(respond("result_completed"))
    with client_for(rec) as client:
        result = client.get_result(JOB_ID)
    assert len(result.segments) == 3
    assert rec.requests[0].url.path == f"/trd/v3/job/result/{JOB_ID}"


def test_result_201_compatibility():
    rec = Recorder(httpx.Response(201, json={"message": "job in progress"}))
    with client_for(rec) as client, pytest.raises(TRDJobNotCompletedError) as exc:
        client.get_result(JOB_ID)
    assert exc.value.job_id == JOB_ID


def test_get_result_csv():
    rec = Recorder(respond("result_csv"))
    with client_for(rec) as client:
        csv = client.get_result_csv(JOB_ID)
    assert csv.startswith("0;1;00:00:00.100")
    assert rec.requests[0].url.params["format"] == "csv"


def test_stop_retry_delete():
    rec = Recorder(respond("stop"), respond("retry"), respond("delete_ok"))
    with client_for(rec) as client:
        client.stop_job(JOB_ID)
        client.retry_job(JOB_ID)
        client.delete_job(JOB_ID)
    assert [(r.method, r.url.path) for r in rec.requests] == [
        ("POST", f"/trd/v3/job/stop/{JOB_ID}"),
        ("POST", f"/trd/v3/job/retry/{JOB_ID}"),
        ("DELETE", f"/trd/v3/job/{JOB_ID}"),
    ]


def test_delete_retries_409(no_sleep):
    rec = Recorder(respond("delete_finishing_409"), respond("delete_ok"))
    with client_for(rec) as client:
        client.delete_job(JOB_ID)
    assert len(rec.requests) == 2
    assert len(no_sleep) == 1


def finishing(retry_after="2"):
    return respond("delete_finishing_409", **{"Retry-After": retry_after})


def test_delete_409_retried_for_the_whole_budget(no_sleep):
    """Retry-After 2 and the default 30 s budget: 15 retries, well past `retries`."""
    rec = Recorder(*[finishing()] * 15, respond("delete_ok"))
    with client_for(rec) as client:
        client.delete_job(JOB_ID)
    assert len(rec.requests) == 16
    assert no_sleep == [2.0] * 15


def test_delete_409_gives_up_after_the_budget(no_sleep):
    rec = Recorder(finishing())
    with client_for(rec, delete_conflict_timeout=7) as client:
        with pytest.raises(TRDConflictError) as exc:
            client.delete_job(JOB_ID)
    assert no_sleep == [2.0, 2.0, 2.0]  # a 4th wait would go past 7 s
    assert len(rec.requests) == 4
    assert exc.value.message == "job is finishing, try again later"


def test_delete_409_budget_zero_does_not_retry(no_sleep):
    rec = Recorder(finishing())
    with client_for(rec, delete_conflict_timeout=0) as client:
        with pytest.raises(TRDConflictError):
            client.delete_job(JOB_ID)
    assert len(rec.requests) == 1 and no_sleep == []


def test_delete_409_and_network_errors_have_separate_counts(no_sleep):
    """`retries=1` spent on a network error does not stop the 409 retries, and the
    409s do not spend `retries`."""
    responses = [finishing(), finishing(), None, finishing(), respond("delete_ok")]

    def handler(request):
        response = responses.pop(0)
        if response is None:
            raise httpx.ConnectError("refused")
        return response

    with client_for(handler, retries=1) as client:
        client.delete_job(JOB_ID)
    assert responses == []
    assert len(no_sleep) == 4


def test_get_retries_503_then_gives_up(no_sleep):
    rec = Recorder(httpx.Response(503, json={"message": "x"}))
    with client_for(rec, retries=2) as client, pytest.raises(TRDOverloadedError):
        client.get_status(JOB_ID)
    assert len(rec.requests) == 3
    assert len(no_sleep) == 2


def test_connection_error(no_sleep):
    def down(request):
        raise httpx.ConnectError("refused")

    with client_for(down, retries=1) as client, pytest.raises(TRDConnectionError):
        client.get_status(JOB_ID)
    assert len(no_sleep) == 1


def test_not_found():
    with client_for(Recorder(respond("error_not_found_404"))) as client:
        with pytest.raises(TRDNotFoundError):
            client.get_status(JOB_ID)


def test_list_jobs():
    rec = Recorder(respond("list_page"))
    with client_for(rec) as client:
        page = client.list_jobs(tag="t-1", page=2, limit=10)
    assert page.page == 1
    params = rec.requests[0].url.params
    assert (params["tag"], params["page"], params["limit"]) == ("t-1", "2", "10")


def test_iter_jobs_walks_pages():
    def page(n, count):
        return {
            "page": n,
            "limit": 2,
            "results": [status_body("COMPLETED", tag=f"p{n}-{i}") for i in range(count)],
        }

    rec = Recorder(
        httpx.Response(200, json=page(1, 2)),
        httpx.Response(200, json=page(2, 2)),
        httpx.Response(200, json=page(3, 1)),
    )
    with client_for(rec) as client:
        tags = [job.tag for job in client.iter_jobs(limit=2)]
    assert tags == ["p1-0", "p1-1", "p2-0", "p2-1", "p3-0"]
    assert [r.url.params["page"] for r in rec.requests] == ["1", "2", "3"]


def test_query_jobs_and_results():
    rec = Recorder(respond("query_status_page"), respond("query_result_page"))
    start = datetime(2026, 12, 1, tzinfo=UTC)
    with client_for(rec) as client:
        client.query_jobs(tag=["a-1", "b-2"], status=[JobStatus.COMPLETED], start_date=start)
        results = client.query_results(filename=["x.wav"])
    assert all(isinstance(r, JobResult) for r in results.results)
    first, second = (r.url.params for r in rec.requests)
    assert first.get_list("tag") == ["a-1", "b-2"]
    assert first.get_list("status") == ["COMPLETED"]
    assert first["start_date"] == start.isoformat()
    assert "result" not in first
    assert second["result"] == "true"
    assert second.get_list("filename") == ["x.wav"]


# --- waiting ----------------------------------------------------------------------


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_wait_for_result(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("cpqd.trd.sdk._base.sleep", clock.sleep)
    rec = Recorder(
        httpx.Response(200, json=status_body("QUEUED")),
        httpx.Response(200, json=status_body("IN_PROGRESS")),
        httpx.Response(200, json=status_body("IN_PROGRESS")),
        respond("status_completed"),
        respond("result_completed"),
    )
    with client_for(rec, clock=clock) as client:
        result = client.wait_for_result(JOB_ID, timeout=60, poll_interval=3)
    assert len(result.segments) == 3
    assert clock.now == 1 + 2 + 3  # interval doubles up to poll_interval
    assert rec.requests[-1].url.path.startswith("/trd/v3/job/result/")


@pytest.mark.parametrize("status", ["FAILED", "STOPPED", "DELETED"])
def test_wait_final_states(status, monkeypatch):
    monkeypatch.setattr("cpqd.trd.sdk._base.sleep", lambda s: None)
    body = status_body(status, failure_reason="reason", failure_code="CODE")
    with client_for(Recorder(httpx.Response(200, json=body))) as client:
        with pytest.raises(TRDJobNotCompletedError) as exc:
            client.wait_for_result(JOB_ID)
    assert (exc.value.status, exc.value.failure_reason, exc.value.failure_code) == (
        status,
        "reason",
        "CODE",
    )


def test_wait_timeout(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("cpqd.trd.sdk._base.sleep", clock.sleep)
    rec = Recorder(httpx.Response(200, json=status_body("IN_PROGRESS")))
    with client_for(rec, clock=clock) as client, pytest.raises(TRDTimeoutError):
        client.wait_for_result(JOB_ID, timeout=10, poll_interval=5)
    assert clock.now <= 10


# --- webhook ----------------------------------------------------------------------


def test_webhook_test():
    rec = Recorder(respond("webhook_test"))
    with client_for(rec) as client:
        result = client.webhook_test("https://cb.example/x")
    assert result.delivered is True
    assert rec.requests[0].url.params["url"] == "https://cb.example/x"


def test_webhook_validate():
    rec = Recorder(respond("webhook_validate"))
    with client_for(rec) as client:
        result = client.webhook_validate("https://cb.example", token="t", crt="CERT")
    assert result.reachable is False
    request = rec.requests[0]
    assert request.method == "POST"
    assert json.loads(request.read()) == {"token": "t", "crt": "CERT"}


# --- token ------------------------------------------------------------------------


class CountingProvider:
    """Caches its token like a real provider; `invalidate` makes the next one."""

    def __init__(self):
        self.n = 1
        self.invalidated = 0

    def get_token(self):
        return f"tok-{self.n}"

    def invalidate(self, token):
        self.invalidated += 1
        self.n += 1


def test_403_invalid_token_renews_once():
    provider = CountingProvider()
    rec = Recorder(respond("error_invalid_token_403"), respond("status_completed"))
    with client_for(rec, token=None, auth=provider) as client:
        client.get_status(JOB_ID)
    assert provider.invalidated == 1
    assert [r.headers["Authorization"] for r in rec.requests] == ["Bearer tok-1", "Bearer tok-2"]


def test_403_renews_the_upload_too():
    provider = CountingProvider()
    rec = Recorder(respond("error_invalid_token_403"), respond("create_upload"))
    with client_for(rec, token=None, auth=provider) as client:
        client.create_job(file=io.BytesIO(b"RIFF-conteudo"), filename="a.wav")
    assert all(b"RIFF-conteudo" in r.read() for r in rec.requests)


def test_403_twice_raises_auth_error():
    provider = CountingProvider()
    rec = Recorder(respond("error_invalid_token_403"))
    with client_for(rec, token=None, auth=provider) as client, pytest.raises(TRDAuthError):
        client.get_status(JOB_ID)
    assert len(rec.requests) == 2


def test_permission_403_does_not_renew():
    provider = CountingProvider()
    rec = Recorder(respond("error_permission_403"))
    with client_for(rec, token=None, auth=provider) as client:
        with pytest.raises(TRDPermissionError):
            client.create_job(url="https://audio.example/a.wav")
    assert provider.invalidated == 0
    assert len(rec.requests) == 1


def test_without_token(monkeypatch):
    monkeypatch.delenv("TRD_TOKEN", raising=False)
    rec = Recorder(respond("webhook_test"))
    with client_for(rec, token=None) as client:
        client.webhook_test("https://cb.example")
    assert "Authorization" not in rec.requests[0].headers


def test_secret_out_of_client_repr():
    client = client_for(Recorder(respond("webhook_test")), token=None, auth=StaticToken("s3cr3t"))
    assert "s3cr3t" not in repr(client)


def test_unknown_status_is_not_final(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("cpqd.trd.sdk._base.sleep", clock.sleep)
    rec = Recorder(httpx.Response(200, json=status_body("NEW_STATUS")))
    with client_for(rec, clock=clock) as client, pytest.raises(TRDTimeoutError):
        client.wait_for_result(JOB_ID, timeout=3)


def test_base_url_without_http_client():
    rec = Recorder(respond("status_completed"))
    client = TranscriptionClient("https://trd.example/trd/v3/", token="t")
    client._http = mock_http(rec)
    client.get_status("x")
    assert str(rec.requests[0].url) == "https://trd.example/trd/v3/job/status/x"
    client.close()


def test_csv_fixture_content_type():
    assert fixture("result_csv")["headers"]["content-type"].startswith("text/csv")
