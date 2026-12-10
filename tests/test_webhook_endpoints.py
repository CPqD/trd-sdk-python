"""`/webhook/endpoints` resource on both clients, with the recorded v3 responses."""

import json
from datetime import timedelta

import httpx
import pytest

from cpqd.trd.sdk import (
    AsyncTranscriptionClient,
    TranscriptionClient,
    TRDAPIError,
    TRDConflictError,
    TRDNotFoundError,
    TRDValidationError,
    WebhookEndpoint,
    WebhookEndpointCreated,
    WebhookSecretRotated,
)
from tests.conftest import BASE_URL, Recorder, fixture, mock_async_http, mock_http, respond

CREATED = fixture("webhook_endpoint_create")["body"]
ENDPOINT_ID = CREATED["id"]
URL = CREATED["url"]
ROTATED_SECRET = fixture("webhook_secret_rotate")["body"]["secret"]


def sync_client(handler) -> TranscriptionClient:
    return TranscriptionClient(BASE_URL, token="tok", http_client=mock_http(handler))


def async_client(handler) -> AsyncTranscriptionClient:
    return AsyncTranscriptionClient(BASE_URL, token="tok", http_client=mock_async_http(handler))


# --- sync -------------------------------------------------------------------------


def test_create():
    rec = Recorder(respond("webhook_endpoint_create"))
    with sync_client(rec) as client:
        created = client.webhook_endpoint_create(URL, token="tok-123456789")
    assert isinstance(created, WebhookEndpointCreated)
    assert (created.id, created.url) == (ENDPOINT_ID, URL)
    assert created.secret.startswith("whsec_")
    assert created.secret not in repr(created)
    assert created.created_at is not None
    [request] = rec.requests
    assert (request.method, request.url.path) == ("POST", "/trd/v3/webhook/endpoints")
    assert json.loads(request.read()) == {"url": URL, "token": "tok-123456789"}


def test_create_409_is_not_retried(no_sleep):
    rec = Recorder(httpx.Response(409, json={"message": "webhook endpoint already exists"}))
    with sync_client(rec) as client, pytest.raises(TRDConflictError):
        client.webhook_endpoint_create(URL)
    assert len(rec.requests) == 1 and no_sleep == []


def test_create_503_not_configured_is_not_retried(no_sleep):
    rec = Recorder(httpx.Response(503, json={"message": "webhook signing not configured"}))
    with sync_client(rec) as client, pytest.raises(TRDAPIError) as exc:
        client.webhook_endpoint_create(URL)
    assert exc.value.status_code == 503
    assert len(rec.requests) == 1 and no_sleep == []


def test_create_token_and_crt_out_of_exception():
    echoed = {
        "detail": [
            {
                "type": "value_error",
                "loc": ["body", "token"],
                "msg": "bad",
                "input": {"token": "token-secret-1", "crt": "-----BEGIN CERT-----"},
            }
        ]
    }
    rec = Recorder(httpx.Response(422, json=echoed))
    with sync_client(rec) as client, pytest.raises(TRDValidationError) as exc:
        client.webhook_endpoint_create(URL, token="token-secret-1", crt="-----BEGIN CERT-----")
    text = str(exc.value) + repr(exc.value.body)
    assert "token-secret-1" not in text
    assert "BEGIN CERT" not in text


def test_list_and_get():
    rec = Recorder(respond("webhook_endpoints"), respond("webhook_endpoint"))
    with sync_client(rec) as client:
        [listed] = client.webhook_endpoints()
        one = client.webhook_endpoint(ENDPOINT_ID)
    for item in (listed, one):
        assert isinstance(item, WebhookEndpoint)
        assert (item.id, item.url, item.signed, item.token_set, item.crt_set) == (
            ENDPOINT_ID,
            URL,
            True,
            True,
            False,
        )
    assert [r.url.path for r in rec.requests] == [
        "/trd/v3/webhook/endpoints",
        f"/trd/v3/webhook/endpoints/{ENDPOINT_ID}",
    ]


def test_get_404():
    with sync_client(Recorder(respond("webhook_endpoint_404"))) as client:
        with pytest.raises(TRDNotFoundError) as exc:
            client.webhook_endpoint("nope")
    assert exc.value.message == "webhook endpoint not found"


def test_delete_204():
    rec = Recorder(respond("webhook_endpoint_delete"))
    with sync_client(rec) as client:
        assert client.webhook_endpoint_delete(ENDPOINT_ID) is None
    assert (rec.requests[0].method, rec.requests[0].url.path) == (
        "DELETE",
        f"/trd/v3/webhook/endpoints/{ENDPOINT_ID}",
    )


def test_rotate_without_and_with_expire_previous_after():
    rec = Recorder(respond("webhook_secret_rotate"), respond("webhook_secret_rotate"))
    with sync_client(rec) as client:
        rotated = client.webhook_secret_rotate(ENDPOINT_ID)
        client.webhook_secret_rotate(ENDPOINT_ID, expire_previous_after=timedelta(0))
    assert isinstance(rotated, WebhookSecretRotated)
    assert rotated.secret == ROTATED_SECRET
    assert ROTATED_SECRET not in repr(rotated)
    assert rotated.previous_expires_at is not None
    first, second = rec.requests
    assert first.url.path == f"/trd/v3/webhook/endpoints/{ENDPOINT_ID}/secret/rotate"
    assert first.read() == b""
    assert json.loads(second.read()) == {"expire_previous_after": 0}


def test_endpoint_test():
    rec = Recorder(respond("webhook_test"))
    with sync_client(rec) as client:
        result = client.webhook_endpoint_test(ENDPOINT_ID)
    assert (result.delivered, result.outcome) == (True, "ok")
    assert (rec.requests[0].method, rec.requests[0].url.path) == (
        "POST",
        f"/trd/v3/webhook/endpoints/{ENDPOINT_ID}/test",
    )


# --- async ------------------------------------------------------------------------


async def test_async_lifecycle():
    rec = Recorder(
        respond("webhook_endpoint_create"),
        respond("webhook_endpoints"),
        respond("webhook_endpoint"),
        respond("webhook_test"),
        respond("webhook_secret_rotate"),
        respond("webhook_endpoint_delete"),
    )
    async with async_client(rec) as client:
        created = await client.webhook_endpoint_create(URL, crt="PEM")
        [listed] = await client.webhook_endpoints()
        one = await client.webhook_endpoint(ENDPOINT_ID)
        tested = await client.webhook_endpoint_test(ENDPOINT_ID)
        rotated = await client.webhook_secret_rotate(ENDPOINT_ID, expire_previous_after=3600)
        deleted = await client.webhook_endpoint_delete(ENDPOINT_ID)
    assert created.secret.startswith("whsec_")
    assert listed.id == one.id == ENDPOINT_ID
    assert tested.delivered is True
    assert rotated.secret == ROTATED_SECRET
    assert deleted is None
    assert [(r.method, r.url.path.removeprefix("/trd/v3")) for r in rec.requests] == [
        ("POST", "/webhook/endpoints"),
        ("GET", "/webhook/endpoints"),
        ("GET", f"/webhook/endpoints/{ENDPOINT_ID}"),
        ("POST", f"/webhook/endpoints/{ENDPOINT_ID}/test"),
        ("POST", f"/webhook/endpoints/{ENDPOINT_ID}/secret/rotate"),
        ("DELETE", f"/webhook/endpoints/{ENDPOINT_ID}"),
    ]
    assert json.loads(rec.requests[0].read()) == {"url": URL, "crt": "PEM"}
    assert json.loads(rec.requests[4].read()) == {"expire_previous_after": 3600}


async def test_async_create_409():
    rec = Recorder(httpx.Response(409, json={"message": "webhook endpoint already exists"}))
    async with async_client(rec) as client:
        with pytest.raises(TRDConflictError):
            await client.webhook_endpoint_create(URL)
    assert len(rec.requests) == 1


async def test_async_get_404():
    async with async_client(Recorder(respond("webhook_endpoint_404"))) as client:
        with pytest.raises(TRDNotFoundError):
            await client.webhook_endpoint("nope")


# --- parity -----------------------------------------------------------------------

METHODS = [
    "webhook_endpoint_create",
    "webhook_endpoints",
    "webhook_endpoint",
    "webhook_endpoint_delete",
    "webhook_secret_rotate",
    "webhook_endpoint_test",
]


@pytest.mark.parametrize("name", METHODS)
def test_both_clients_have_the_method(name):
    import inspect

    sync = inspect.signature(getattr(TranscriptionClient, name))
    asyn = inspect.signature(getattr(AsyncTranscriptionClient, name))
    assert sync.parameters.keys() == asyn.parameters.keys()
    assert inspect.iscoroutinefunction(getattr(AsyncTranscriptionClient, name))
