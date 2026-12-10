"""Standard Webhooks v1 signature (`verify_signature`, `parse_webhook(secret=...)`,
`WebhookReceiver(secret=...)`)."""

import base64
import hashlib
import hmac
import json
import time

import httpx
import pytest

from cpqd.trd.sdk import TRDWebhookSignatureError, TRDWebhookTokenError, verify_signature
from cpqd.trd.sdk.webhook import WebhookReceiver, parse_webhook
from tests.conftest import fixture

# Official test vector of the Standard Webhooks specification
VECTOR_SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
VECTOR_ID = "msg_p5jXN8AQM9LWM0D4loKWxJek"
VECTOR_TIMESTAMP = 1614265330
VECTOR_BODY = b'{"test": 2432232314}'
VECTOR_SIGNATURE = "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="

SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()
OTHER_SECRET = "whsec_" + base64.b64encode(b"o" * 32).decode()
PAYLOAD = fixture("webhook_payload")["body"]
JOB_ID = PAYLOAD["job"]["id"]
TOKEN = PAYLOAD["token"]
BODY = json.dumps(PAYLOAD).encode()
NOW = 1_800_000_000


def sign(secret: str, msg_id: str, timestamp: int, body: bytes) -> str:
    """Independent of the SDK: what the TRD API (webhook_signing.sign) sends."""
    key = base64.b64decode(secret.removeprefix("whsec_"))
    digest = hmac.new(key, f"{msg_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def headers(*secrets: str, body: bytes = BODY, msg_id: str = JOB_ID, timestamp: int = NOW):
    return {
        "webhook-id": msg_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": " ".join(sign(s, msg_id, timestamp, body) for s in secrets),
    }


# --- verify_signature ---------------------------------------------------------------


def test_official_test_vector():
    vector = {
        "webhook-id": VECTOR_ID,
        "webhook-timestamp": str(VECTOR_TIMESTAMP),
        "webhook-signature": VECTOR_SIGNATURE,
    }
    assert sign(VECTOR_SECRET, VECTOR_ID, VECTOR_TIMESTAMP, VECTOR_BODY) == VECTOR_SIGNATURE
    got = verify_signature(VECTOR_BODY, vector, VECTOR_SECRET, now=VECTOR_TIMESTAMP)
    assert got == VECTOR_ID


def test_header_names_are_case_insensitive():
    mixed = {k.title(): v for k, v in headers(SECRET).items()}
    assert set(mixed) == {"Webhook-Id", "Webhook-Timestamp", "Webhook-Signature"}
    assert verify_signature(BODY, mixed, SECRET, now=NOW) == JOB_ID


def test_two_signatures_during_rotation_either_secret():
    both = headers(OTHER_SECRET, SECRET)  # newest first, as the API sends
    assert verify_signature(BODY, both, SECRET, now=NOW) == JOB_ID
    assert verify_signature(BODY, both, OTHER_SECRET, now=NOW) == JOB_ID


def test_several_secrets_on_the_receiver_side():
    """The receiver's own rotation window: the old and the new secret."""
    assert verify_signature(BODY, headers(SECRET), [OTHER_SECRET, SECRET], now=NOW) == JOB_ID


def test_wrong_secret():
    with pytest.raises(TRDWebhookSignatureError, match="does not match"):
        verify_signature(BODY, headers(SECRET), OTHER_SECRET, now=NOW)


def test_tampered_body():
    tampered = BODY.replace(b"COMPLETED", b"FAILED")
    assert tampered != BODY
    with pytest.raises(TRDWebhookSignatureError):
        verify_signature(tampered, headers(SECRET), SECRET, now=NOW)


def test_tampered_id_or_timestamp():
    for changed in ({"webhook-id": "other"}, {"webhook-timestamp": str(NOW + 1)}):
        with pytest.raises(TRDWebhookSignatureError):
            verify_signature(BODY, {**headers(SECRET), **changed}, SECRET, now=NOW)


@pytest.mark.parametrize("offset", [-301, 301, -86400, 86400])
def test_timestamp_outside_tolerance(offset):
    signed = headers(SECRET, timestamp=NOW + offset)
    with pytest.raises(TRDWebhookSignatureError, match="tolerance"):
        verify_signature(BODY, signed, SECRET, now=NOW)


@pytest.mark.parametrize("offset", [-300, 0, 300])
def test_timestamp_within_tolerance(offset):
    signed = headers(SECRET, timestamp=NOW + offset)
    assert verify_signature(BODY, signed, SECRET, now=NOW) == JOB_ID


def test_custom_tolerance():
    signed = headers(SECRET, timestamp=NOW - 1000)
    assert verify_signature(BODY, signed, SECRET, now=NOW, tolerance=1000) == JOB_ID


def test_default_now_is_the_current_time():
    now = int(time.time())
    assert verify_signature(BODY, headers(SECRET, timestamp=now), SECRET) == JOB_ID
    with pytest.raises(TRDWebhookSignatureError):
        verify_signature(BODY, headers(SECRET, timestamp=now - 3600), SECRET)


@pytest.mark.parametrize("missing", ["webhook-id", "webhook-timestamp", "webhook-signature"])
def test_missing_header(missing):
    partial = {k: v for k, v in headers(SECRET).items() if k != missing}
    with pytest.raises(TRDWebhookSignatureError, match="missing"):
        verify_signature(BODY, partial, SECRET, now=NOW)


def test_no_headers():
    with pytest.raises(TRDWebhookSignatureError):
        verify_signature(BODY, {}, SECRET, now=NOW)


def test_malformed_timestamp():
    with pytest.raises(TRDWebhookSignatureError, match="timestamp"):
        verify_signature(BODY, {**headers(SECRET), "webhook-timestamp": "soon"}, SECRET, now=NOW)


def test_non_v1_entries_are_ignored():
    good = headers(SECRET)["webhook-signature"]
    mixed = {**headers(SECRET), "webhook-signature": f"v2,abc v1a,xyz {good} garbage"}
    assert verify_signature(BODY, mixed, SECRET, now=NOW) == JOB_ID
    only_others = {**headers(SECRET), "webhook-signature": "v2," + good[3:]}
    with pytest.raises(TRDWebhookSignatureError, match="no v1"):
        verify_signature(BODY, only_others, SECRET, now=NOW)


def test_non_ascii_body_is_signed_as_sent():
    body = json.dumps({**PAYLOAD, "job": {**PAYLOAD["job"], "tag": "ação-é"}}, ensure_ascii=False)
    raw = body.encode()
    assert "ç".encode() in raw
    signed = headers(SECRET, body=raw)
    assert verify_signature(raw, signed, SECRET, now=NOW) == JOB_ID
    # the same JSON re-serialized with escapes is other bytes: the signature fails
    escaped = json.dumps(json.loads(raw)).encode()
    with pytest.raises(TRDWebhookSignatureError):
        verify_signature(escaped, signed, SECRET, now=NOW)


@pytest.mark.parametrize("secret", ["", [], "whsec_not base64!"])
def test_bad_secret_is_a_value_error(secret):
    with pytest.raises(ValueError) as exc:
        verify_signature(BODY, headers(SECRET), secret, now=NOW)
    assert not isinstance(exc.value, TRDWebhookSignatureError)
    assert "not base64" not in str(exc.value)


# --- parse_webhook ------------------------------------------------------------------


def test_parse_with_secret_exposes_webhook_id(monkeypatch):
    monkeypatch.setattr("cpqd.trd.sdk.webhook.time.time", lambda: NOW)
    payload = parse_webhook(BODY, headers(SECRET), secret=SECRET, expected_token=TOKEN)
    assert payload.webhook_id == JOB_ID
    assert payload.job.id == JOB_ID
    assert "webhook_id" not in payload.model_dump()
    assert "webhook_id" not in payload.model_dump_json()
    assert "webhook_id" not in (payload.model_extra or {})


def test_parse_without_secret_is_unchanged():
    payload = parse_webhook(BODY)
    assert payload.webhook_id is None
    assert parse_webhook(BODY, headers(SECRET)).webhook_id is None  # headers not checked


def test_parse_with_secret_requires_headers():
    with pytest.raises(TRDWebhookSignatureError):
        parse_webhook(BODY, secret=SECRET)


def test_parse_verifies_before_parsing(monkeypatch):
    """An unsigned body is never parsed: an invalid body with a bad signature is a
    signature error, not a ValueError."""
    monkeypatch.setattr("cpqd.trd.sdk.webhook.time.time", lambda: NOW)
    with pytest.raises(TRDWebhookSignatureError):
        parse_webhook(b"not json", headers(SECRET), secret=SECRET)


def test_parse_signed_but_wrong_token(monkeypatch):
    monkeypatch.setattr("cpqd.trd.sdk.webhook.time.time", lambda: NOW)
    with pytest.raises(TRDWebhookTokenError):
        parse_webhook(BODY, headers(SECRET), secret=SECRET, expected_token="other")


def test_parse_tolerance(monkeypatch):
    monkeypatch.setattr("cpqd.trd.sdk.webhook.time.time", lambda: NOW + 1000)
    with pytest.raises(TRDWebhookSignatureError):
        parse_webhook(BODY, headers(SECRET), secret=SECRET)
    assert parse_webhook(BODY, headers(SECRET), secret=SECRET, tolerance=1000).webhook_id


# --- WebhookReceiver ----------------------------------------------------------------


def test_receiver_accepts_signed_delivery():
    now = int(time.time())
    with WebhookReceiver("127.0.0.1", 0, secret=SECRET, expected_token=TOKEN) as receiver:
        sent = headers(SECRET, timestamp=now)
        response = httpx.post(f"{receiver.url}/{JOB_ID}", content=BODY, headers=sent)
        assert response.status_code == 200
        assert receiver.wait(JOB_ID, timeout=2).webhook_id == JOB_ID


@pytest.mark.parametrize("kind", ["unsigned", "wrong-secret", "old-timestamp", "tampered"])
def test_receiver_rejects_invalid_signature_401(kind):
    now = int(time.time())
    sent = {
        "unsigned": {},
        "wrong-secret": headers(OTHER_SECRET, timestamp=now),
        "old-timestamp": headers(SECRET, timestamp=now - 3600),
        "tampered": headers(SECRET, timestamp=now, body=b"{}"),
    }[kind]
    with WebhookReceiver("127.0.0.1", 0, secret=SECRET) as receiver:
        response = httpx.post(f"{receiver.url}/{JOB_ID}", content=BODY, headers=sent)
        assert response.status_code == 401
        assert receiver.payloads == []


def test_receiver_with_bad_secret_fails_on_creation():
    with pytest.raises(ValueError):
        WebhookReceiver("127.0.0.1", 0, secret="whsec_###")
