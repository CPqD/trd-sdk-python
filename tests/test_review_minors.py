"""Regressions for the final review minor findings."""

import threading
import time

import httpx
import pytest

from cpqd.trd.sdk import StaticToken, TranscriptionClient, TRDAuthError
from cpqd.trd.sdk._base import error_from_response, scrub
from cpqd.trd.sdk.auth import SLTokenProvider
from cpqd.trd.sdk.exceptions import TRDValidationError
from cpqd.trd.sdk.webhook import WebhookReceiver
from tests.conftest import BASE_URL, Recorder, mock_http, respond

JOB_ID = "6b1a094a665a769ad1d82521"


# --- short secrets do not mangle the message ---------------------------------------


def test_scrub_short_secret_only_masks_exact_values():
    body = {
        "detail": [
            {
                "msg": "field 1 invalid at 1",
                "loc": ["body", "auth_headers"],
                "input": {"X-Flag": "1"},
            }
        ]
    }
    error = scrub(TRDValidationError(422, "field 1 invalid at 1", body), ["1"])
    assert error.message == "field 1 invalid at 1"
    assert error.errors[0]["msg"] == "field 1 invalid at 1"
    assert error.errors[0]["input"] == {"X-Flag": "***"}


def test_scrub_long_secret_is_masked_inside_text():
    error = scrub(
        TRDValidationError(422, "bad header Basic abcdefgh123", {}), ["Basic abcdefgh123"]
    )
    assert "abcdefgh123" not in error.message


# --- missing token is an authentication error --------------------------------------


def test_missing_token_is_auth_error():
    response = httpx.Response(403, json={"message": "Request doesn't have the authorization token"})
    assert type(error_from_response(response)) is TRDAuthError


# --- a provider that cannot renew does not resend ----------------------------------


def test_static_token_is_not_resent_after_rejection():
    rec = Recorder(respond("error_invalid_token_403"), respond("create_upload"))
    with TranscriptionClient(
        BASE_URL, auth=StaticToken("old"), http_client=mock_http(rec)
    ) as client:
        with pytest.raises(TRDAuthError):
            client.create_job(file=b"RIFF" * 1000, filename="a.wav")
    assert len(rec.requests) == 1


# --- bad license server responses ---------------------------------------------------


def sl(handler, clock=None) -> SLTokenProvider:
    kw = {"clock": clock} if clock else {}
    return SLTokenProvider(
        "https://sl.example",
        "u",
        "p",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        **kw,
    )


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>not json</html>"),
        httpx.Response(200, json={"token": "x"}),
        httpx.Response(200, json=["x"]),
    ],
)
def test_bad_sl_response_is_auth_error(response):
    with pytest.raises(TRDAuthError):
        sl(lambda request: response).get_token()


def test_short_expiry_still_caches():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json={"access_token": f"t{len(calls)}", "expires_in": 30})

    now = [0.0]
    provider = sl(handler, clock=lambda: now[0])  # margin 60 > expires_in 30
    provider.get_token()
    now[0] += 10
    provider.get_token()
    assert len(calls) == 1
    now[0] += 10  # past half of the lifetime
    provider.get_token()
    assert len(calls) == 2


def test_missing_expiry_caches_until_rejected():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json={"access_token": f"t{len(calls)}"})

    provider = sl(handler)
    assert provider.get_token() == provider.get_token() == "t1"
    provider.invalidate("t1")
    assert provider.get_token() == "t2"


# --- WebhookReceiver ---------------------------------------------------------------


def test_receiver_docstring_does_not_register_the_bind_address():
    assert "callback_urls=[receiver.url]" not in (WebhookReceiver.__doc__ or "")


def test_stop_without_start_returns():
    receiver = WebhookReceiver("127.0.0.1", 0)
    stopper = threading.Thread(target=receiver.stop, daemon=True)
    stopper.start()
    stopper.join(timeout=3)
    assert not stopper.is_alive()


def test_negative_content_length_is_400():
    import socket

    with WebhookReceiver("127.0.0.1", 0) as receiver:
        host, port = receiver.url.removeprefix("http://").split(":")
        with socket.create_connection((host, int(port)), timeout=3) as s:
            s.sendall(b"POST /x HTTP/1.1\r\nHost: x\r\nContent-Length: -5\r\n\r\n")
            started = time.monotonic()
            reply = s.recv(100)
        assert reply.startswith(b"HTTP/1.0 400") or reply.startswith(b"HTTP/1.1 400")
        assert time.monotonic() - started < 2


# --- the caller's http_client is not changed nor closed ----------------------------


def test_caller_http_client_is_left_alone():
    rec = Recorder(respond("status_completed"))
    http = httpx.Client(transport=httpx.MockTransport(rec), base_url="https://other.example/")
    with TranscriptionClient(BASE_URL, token="t", http_client=http) as client:
        client.get_status(JOB_ID)
    assert str(rec.requests[0].url) == f"{BASE_URL}/job/status/{JOB_ID}"
    assert str(http.base_url) == "https://other.example/"
    assert not http.is_closed
    http.close()


def test_own_http_client_is_closed():
    client = TranscriptionClient(BASE_URL, token="t")
    client.close()
    assert client._http.is_closed
