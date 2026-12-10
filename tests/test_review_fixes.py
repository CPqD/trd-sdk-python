"""Regressions for the final review findings (Important 1-5)."""

import io
import json
import socket
import ssl
import threading
import time

import httpx
import pytest

from cpqd.trd.sdk import (
    AsyncTranscriptionClient,
    TranscriptionClient,
    TRDAuthError,
    TRDError,
)
from cpqd.trd.sdk.auth import SLTokenProvider
from cpqd.trd.sdk.models import WebhookPayload
from cpqd.trd.sdk.webhook import WebhookReceiver
from tests.conftest import BASE_URL, Recorder, fixture, mock_async_http, mock_http, respond

JOB_ID = "6b1a094a665a769ad1d82521"


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    async def async_sleep(self, seconds):
        self.now += seconds


# --- 1: wait_for_result never sleeps past its deadline ------------------------------


def test_wait_for_result_does_not_sleep_past_deadline_on_retry_after(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("cpqd.trd.sdk._base.sleep", clock.sleep)
    rec = Recorder(httpx.Response(503, json={"message": "busy"}, headers={"Retry-After": "3600"}))
    client = TranscriptionClient(BASE_URL, token="t", http_client=mock_http(rec), clock=clock)
    with pytest.raises(TRDError):
        client.wait_for_result(JOB_ID, timeout=10)
    assert clock.now <= 10


async def test_async_wait_for_result_does_not_sleep_past_deadline(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("cpqd.trd.sdk._base.async_sleep", clock.async_sleep)
    rec = Recorder(httpx.Response(503, json={"message": "busy"}, headers={"Retry-After": "3600"}))
    client = AsyncTranscriptionClient(
        BASE_URL, token="t", http_client=mock_async_http(rec), clock=clock
    )
    with pytest.raises(TRDError):
        await client.wait_for_result(JOB_ID, timeout=10)
    assert clock.now <= 10


def test_retry_after_is_capped():
    from cpqd.trd.sdk._base import RetryPolicy

    wait = RetryPolicy().wait(
        "GET", 0, response=httpx.Response(503, headers={"Retry-After": "3600"})
    )
    assert wait is not None and wait <= 60


# --- 2: non-seekable files ---------------------------------------------------------


class Pipe(io.RawIOBase):
    """A stream that cannot seek or tell (like stdin or a download stream)."""

    def __init__(self, data: bytes):
        self._data = io.BytesIO(data)

    def readable(self):
        return True

    def seekable(self):
        return False

    def tell(self):
        raise OSError("Illegal seek")

    def seek(self, *args):
        raise io.UnsupportedOperation("File or stream is not seekable.")  # as a real pipe

    def readinto(self, b):
        chunk = self._data.read(len(b))
        b[: len(chunk)] = chunk
        return len(chunk)


def test_create_job_with_non_seekable_file():
    rec = Recorder(respond("create_upload"))
    with TranscriptionClient(BASE_URL, token="t", http_client=mock_http(rec)) as client:
        client.create_job(file=Pipe(b"RIFF-data"), filename="a.wav")
    assert b"RIFF-data" in rec.requests[0].read()


def test_non_seekable_file_is_not_resent_on_token_rejection():
    rec = Recorder(respond("error_invalid_token_403"), respond("create_upload"))
    with TranscriptionClient(BASE_URL, token="t", http_client=mock_http(rec)) as client:
        with pytest.raises(TRDAuthError):
            client.create_job(file=Pipe(b"RIFF-data"), filename="a.wav")
    assert len(rec.requests) == 1


def test_content_md5_requires_seekable_file():
    with TranscriptionClient(BASE_URL, token="t", http_client=mock_http(Recorder())) as client:
        with pytest.raises(ValueError, match="seekable"):
            client.create_job(file=Pipe(b"x"), filename="a.wav", content_md5=True)


# --- 3: webhook token out of repr ---------------------------------------------------


def test_webhook_payload_token_out_of_repr():
    payload = WebhookPayload.model_validate(fixture("webhook_payload")["body"])
    assert payload.token == "TOKEN-DO-WEBHOOK"
    assert "TOKEN-DO-WEBHOOK" not in repr(payload)
    assert "TOKEN-DO-WEBHOOK" not in str(payload)


# --- 4: TLS receiver does not hang on a silent client -------------------------------


def test_tls_receiver_survives_silent_client_and_stops():
    trustme = pytest.importorskip("trustme")
    ca = trustme.CA()
    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)
    body = json.dumps(fixture("webhook_payload")["body"]).encode()

    receiver = WebhookReceiver("127.0.0.1", 0, ssl_context=server_ctx).start()
    host, port = receiver.url.removeprefix("https://").split(":")
    silent = socket.create_connection((host, int(port)))  # never sends a ClientHello
    try:
        response = httpx.post(
            f"{receiver.url}/{JOB_ID}", content=body, verify=client_ctx, timeout=3
        )
        assert response.status_code == 200
    finally:
        started = time.monotonic()
        stopper = threading.Thread(target=receiver.stop)
        stopper.start()
        stopper.join(timeout=5)
        silent.close()
    assert not stopper.is_alive()
    assert time.monotonic() - started < 5


# --- 5: concurrent renewals do not undo each other ---------------------------------


class FakeSL:
    def __init__(self):
        self.calls = 0
        self.lock = threading.Lock()

    def __call__(self, request):
        with self.lock:
            self.calls += 1
            n = self.calls
        return httpx.Response(200, json={"access_token": f"tok-{n}", "expires_in": 3600})


def test_invalidate_ignores_a_stale_token():
    fake = FakeSL()
    provider = SLTokenProvider(
        "https://sl.example",
        "u",
        "p",
        http_client=httpx.Client(transport=httpx.MockTransport(fake)),
    )
    assert provider.get_token() == "tok-1"
    provider.invalidate("tok-0")  # someone rejected an older token: keep the current one
    assert provider.get_token() == "tok-1"
    provider.invalidate("tok-1")
    assert provider.get_token() == "tok-2"
    assert fake.calls == 2


def test_client_invalidates_the_token_it_sent():
    class Provider:
        def __init__(self):
            self.token = "tok-1"
            self.invalidated: list[str] = []

        def get_token(self):
            return self.token

        def invalidate(self, token):
            self.invalidated.append(token)
            self.token = "tok-2"

    provider = Provider()
    rec = Recorder(respond("error_invalid_token_403"), respond("status_completed"))
    with TranscriptionClient(BASE_URL, auth=provider, http_client=mock_http(rec)) as client:
        client.get_status(JOB_ID)
    assert provider.invalidated == ["tok-1"]
