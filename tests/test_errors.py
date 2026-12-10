import httpx
import pytest

from cpqd.trd.sdk._base import error_from_response, is_token_rejected
from cpqd.trd.sdk.exceptions import (
    TRDAPIError,
    TRDAuthError,
    TRDConflictError,
    TRDNotFoundError,
    TRDOverloadedError,
    TRDPayloadTooLargeError,
    TRDPermissionError,
    TRDRateLimitError,
    TRDValidationError,
)
from tests.conftest import respond


@pytest.mark.parametrize(
    ("name", "kind", "message"),
    [
        ("error_invalid_token_403", TRDAuthError, "Invalid token"),
        ("error_expired_token_403", TRDAuthError, "Invalid token"),
        ("error_permission_403", TRDPermissionError, "Words hints disabled for this user"),
        ("error_not_found_404", TRDNotFoundError, "not found"),
        ("delete_finishing_409", TRDConflictError, "job is finishing, try again later"),
        ("error_config_422", TRDValidationError, "Extra inputs are not permitted"),
    ],
)
def test_error_fixture_becomes_exception(name, kind, message):
    error = error_from_response(respond(name))
    assert type(error) is kind
    assert isinstance(error, TRDAPIError)
    assert message in error.message
    assert error.status_code == respond(name).status_code


def test_422_carries_the_errors():
    error = error_from_response(respond("error_config_422"))
    assert isinstance(error, TRDValidationError)
    assert error.errors[0]["loc"] == ["config", "recognition", "campo_que_nao_existe"]


def test_403_invalid_token_is_auth_error():
    assert is_token_rejected(respond("error_invalid_token_403"))
    assert not is_token_rejected(respond("error_permission_403"))
    assert is_token_rejected(httpx.Response(401, text="no"))


@pytest.mark.parametrize(
    ("status", "kind"),
    [(413, TRDPayloadTooLargeError), (429, TRDRateLimitError), (503, TRDOverloadedError)],
)
def test_limits_with_retry_after(status, kind):
    error = error_from_response(
        httpx.Response(status, json={"message": "x"}, headers={"Retry-After": "7"})
    )
    assert type(error) is kind
    if status != 413:
        assert error.retry_after == 7.0


def test_body_that_is_not_json():
    error = error_from_response(httpx.Response(502, text="<html>bad gateway</html>"))
    assert type(error) is TRDAPIError
    assert error.status_code == 502
    assert "bad gateway" in error.message


@pytest.mark.parametrize("detail", [None, "", []])
def test_message_falls_back_to_message_when_detail_is_empty(detail):
    response = httpx.Response(409, json={"detail": detail, "message": "job is finishing"})
    assert error_from_response(response).message == "job is finishing"


def test_503_webhook_signing_not_configured_is_not_overload():
    """Server configuration (no master key for the signing secrets), not a full queue:
    waiting does not help."""
    error = error_from_response(
        httpx.Response(503, json={"message": "webhook signing not configured"})
    )
    assert type(error) is TRDAPIError
    assert (error.status_code, error.message) == (503, "webhook signing not configured")
