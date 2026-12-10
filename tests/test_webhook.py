import json
import ssl

import httpx
import pytest

from cpqd.trd.sdk import TRDWebhookTokenError
from cpqd.trd.sdk.webhook import WebhookReceiver, parse_webhook
from tests.conftest import fixture

PAYLOAD = fixture("webhook_payload")["body"]
BODY = json.dumps(PAYLOAD).encode()
JOB_ID = PAYLOAD["job"]["id"]
TOKEN = PAYLOAD["token"]


def test_parse_fixture_webhook_payload():
    payload = parse_webhook(BODY, expected_token=TOKEN)
    assert payload.job.id == JOB_ID
    assert len(payload.segments) == 3


def test_parse_without_expected_token():
    assert parse_webhook(BODY).token == TOKEN


def test_wrong_token():
    with pytest.raises(TRDWebhookTokenError) as exc:
        parse_webhook(BODY, expected_token="other")
    assert TOKEN not in str(exc.value)


def test_missing_token_when_expected():
    body = json.dumps({**PAYLOAD, "token": None}).encode()
    with pytest.raises(TRDWebhookTokenError):
        parse_webhook(body, expected_token=TOKEN)


def test_invalid_body():
    with pytest.raises(ValueError):
        parse_webhook(b"not json")


def test_receiver_receives_and_waits():
    with WebhookReceiver("127.0.0.1", 0, expected_token=TOKEN) as receiver:
        response = httpx.post(f"{receiver.url}/cb/{JOB_ID}", content=BODY)
        assert response.status_code == 200
        payload = receiver.wait(JOB_ID, timeout=2)
    assert payload.job.id == JOB_ID
    assert [p.job.id for p in receiver.payloads] == [JOB_ID]


def test_receiver_waits_for_late_delivery():
    import threading

    with WebhookReceiver("127.0.0.1", 0) as receiver:
        timer = threading.Timer(0.1, lambda: httpx.post(f"{receiver.url}/{JOB_ID}", content=BODY))
        timer.start()
        assert receiver.wait(JOB_ID, timeout=3).job.id == JOB_ID
        timer.join()


def test_receiver_wrong_token_401():
    with WebhookReceiver("127.0.0.1", 0, expected_token="other") as receiver:
        response = httpx.post(f"{receiver.url}/{JOB_ID}", content=BODY)
        assert response.status_code == 401
        assert receiver.payloads == []


def test_receiver_invalid_body_400():
    with WebhookReceiver("127.0.0.1", 0) as receiver:
        assert httpx.post(f"{receiver.url}/{JOB_ID}", content=b"{").status_code == 400
        assert httpx.get(f"{receiver.url}/{JOB_ID}").status_code == 405
        assert receiver.payloads == []


def test_receiver_wait_timeout():
    with WebhookReceiver("127.0.0.1", 0) as receiver, pytest.raises(TimeoutError):
        receiver.wait(JOB_ID, timeout=0.2)


def test_receiver_https_com_ssl_context():
    trustme = pytest.importorskip("trustme")
    ca = trustme.CA()
    cert = ca.issue_cert("127.0.0.1")
    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    cert.configure_cert(server_ctx)
    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)
    with WebhookReceiver("127.0.0.1", 0, ssl_context=server_ctx) as receiver:
        assert receiver.url.startswith("https://")
        response = httpx.post(f"{receiver.url}/{JOB_ID}", content=BODY, verify=client_ctx)
        assert response.status_code == 200
        assert receiver.wait(JOB_ID, timeout=2).job.id == JOB_ID
