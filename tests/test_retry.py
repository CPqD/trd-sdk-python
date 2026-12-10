from datetime import timedelta

import httpx
import pytest

from cpqd.trd.sdk._base import (
    Retrying,
    RetryPolicy,
    build_create_json,
    build_create_multipart,
    build_webhook_validate,
    spec_webhook_endpoint_create,
    spec_webhook_secret_rotate,
)

CONNECT = httpx.ConnectError("refused")


def policy(retries=3):
    return RetryPolicy(retries=retries, jitter=lambda: 1.0)


def resp(status, **headers):
    return httpx.Response(status, headers=headers)


def test_create_is_not_retried():
    p = policy()
    for outcome in (resp(503, **{"Retry-After": "1"}), resp(429), resp(502)):
        assert p.wait("POST", 0, response=outcome) is None
    assert p.wait("POST", 0, error=CONNECT) is None


def test_get_retries_503_with_retry_after():
    assert policy().wait("GET", 0, response=resp(503, **{"Retry-After": "4"})) == 4.0


def test_get_retries_connection_error_with_backoff():
    p = policy()
    assert [p.wait("GET", n, error=CONNECT) for n in range(3)] == [0.5, 1.0, 2.0]
    assert p.wait("GET", 3, error=CONNECT) is None


def test_backoff_has_a_cap():
    assert (
        RetryPolicy(retries=20, cap=8.0, jitter=lambda: 1.0).wait("GET", 10, response=resp(502))
        == 8.0
    )


def test_delete_retries_409():
    assert policy().wait("DELETE", 0, response=resp(409)) == 0.5
    assert policy().wait("GET", 0, response=resp(409)) is None


@pytest.mark.parametrize("status", [200, 400, 403, 404, 413, 422])
def test_no_retry(status):
    assert policy().wait("GET", 0, response=resp(status)) is None


def test_retries_zero():
    assert policy(retries=0).wait("GET", 0, response=resp(503)) is None


def test_multipart_uses_upload_file_and_tag_in_query():
    spec = build_create_multipart(
        file=b"RIFF....",
        filename="a.wav",
        config={"recognition": {"tasks": ["gender"]}},
        tag="my-tag",
        callback_urls=["https://cb.example/a", "https://cb.example/b"],
        content_md5=None,
    )
    assert (spec.method, spec.path) == ("POST", "/job/create")
    assert spec.params == {"tag": "my-tag"}
    assert spec.files == {"upload_file": ("a.wav", b"RIFF....")}
    assert spec.data == {
        "config": '{"recognition": {"tasks": ["gender"]}}',
        "callback_urls": ["https://cb.example/a", "https://cb.example/b"],
    }
    assert "Content-MD5" not in spec.headers


def test_content_md5_computed():
    spec = build_create_multipart(
        file=b"abc",
        filename="a.wav",
        config=None,
        tag=None,
        callback_urls=None,
        content_md5=True,
    )
    assert spec.headers["Content-MD5"] == "900150983cd24fb0d6963f7d28e17f72"
    assert spec.data == {}
    assert spec.params == {}


def test_content_md5_of_open_file(tmp_path):
    path = tmp_path / "a.wav"
    path.write_bytes(b"abc")
    with path.open("rb") as f:
        spec = build_create_multipart(
            file=f, filename=None, config=None, tag=None, callback_urls=None, content_md5=True
        )
        assert f.tell() == 0  # rewound for the upload
    assert spec.headers["Content-MD5"] == "900150983cd24fb0d6963f7d28e17f72"
    assert spec.files["upload_file"][0] == "a.wav"


def test_create_by_url():
    spec = build_create_json(
        url="https://audio.example/a.wav",
        config={"language": "pt-BR"},
        tag="t-1",
        callback_urls=["https://cb.example/a"],
        auth_headers={"Authorization": "Basic secret"},
    )
    assert (spec.method, spec.path, spec.params) == ("POST", "/job/create", {"tag": "t-1"})
    assert spec.json == {
        "url": "https://audio.example/a.wav",
        "config": {"language": "pt-BR"},
        "callback_urls": ["https://cb.example/a"],
        "auth_headers": {"Authorization": "Basic secret"},
    }
    assert "secret" not in repr(spec)


def test_webhook_validate_get_without_token_or_crt():
    spec = build_webhook_validate("https://cb.example", token=None, crt=None, timeout=2, retries=1)
    assert (spec.method, spec.path) == ("GET", "/webhook/validate")
    assert spec.params == {"url": "https://cb.example", "timeout": 2, "retries": 1}
    assert spec.json is None


def test_webhook_validate_post_with_token():
    spec = build_webhook_validate(
        "https://cb.example", token="t", crt=None, timeout=None, retries=None
    )
    assert (spec.method, spec.params, spec.json) == (
        "POST",
        {"url": "https://cb.example"},
        {"token": "t"},
    )
    assert "'t'" not in repr(spec)


# --- DELETE 409: own time budget --------------------------------------------------


def conflict(retry_after=None):
    return resp(409, **({"Retry-After": retry_after} if retry_after is not None else {}))


def test_delete_409_honors_retry_after_within_the_budget():
    p = RetryPolicy(retries=3, delete_conflict_timeout=5.0, jitter=lambda: 1.0)
    response = conflict("2")
    assert p.wait("DELETE", 0, response=response, conflict_waited=0.0) == 2.0
    assert p.wait("DELETE", 1, response=response, conflict_waited=2.0) == 2.0
    assert p.wait("DELETE", 2, response=response, conflict_waited=4.0) is None  # 6 > 5


def test_delete_409_does_not_depend_on_retries():
    p = RetryPolicy(retries=0, delete_conflict_timeout=30.0, jitter=lambda: 1.0)
    assert p.wait("DELETE", 10, response=conflict("2"), conflict_waited=10.0) == 2.0
    assert p.wait("GET", 0, response=resp(503)) is None


def test_delete_409_retry_after_capped_by_max_retry_after():
    p = RetryPolicy(max_retry_after=3.0, delete_conflict_timeout=30.0, jitter=lambda: 1.0)
    assert p.wait("DELETE", 0, response=conflict("120")) == 3.0


def test_delete_409_without_retry_after_uses_backoff():
    p = RetryPolicy(delete_conflict_timeout=30.0, jitter=lambda: 1.0)
    assert [p.wait("DELETE", n, response=conflict()) for n in range(5)] == [
        0.5,
        1.0,
        2.0,
        4.0,
        8.0,
    ]


def test_delete_409_retry_after_zero_still_waits():
    """`Retry-After: 0` would retry without pause until the end of times."""
    p = RetryPolicy(delete_conflict_timeout=30.0, jitter=lambda: 1.0)
    assert p.wait("DELETE", 0, response=conflict("0")) == 0.5


def test_delete_409_budget_zero_disables():
    p = RetryPolicy(delete_conflict_timeout=0, jitter=lambda: 1.0)
    assert p.wait("DELETE", 0, response=conflict("2")) is None


def test_retrying_counts_conflicts_apart_from_the_other_retries():
    retrying = Retrying(RetryPolicy(retries=1, delete_conflict_timeout=4.0, jitter=lambda: 1.0))
    assert retrying.next("DELETE", response=conflict("2")) == 2.0
    assert retrying.next("DELETE", error=CONNECT) == 0.5  # retries=1 still available
    assert retrying.next("DELETE", response=conflict("2")) == 2.0
    assert retrying.next("DELETE", response=resp(503)) is None  # retries spent
    assert retrying.next("DELETE", response=conflict("2")) is None  # budget spent
    assert (retrying.attempt, retrying.conflicts, retrying.conflict_waited) == (1, 2, 4.0)


# --- Content-MD5 by URL -----------------------------------------------------------


def url_spec(content_md5):
    return build_create_json(
        url="https://audio.example/a.wav",
        config=None,
        tag=None,
        callback_urls=None,
        auth_headers=None,
        content_md5=content_md5,
    )


def test_create_by_url_sends_content_md5_header():
    spec = url_spec("900150983cd24fb0d6963f7d28e17f72")
    assert spec.headers == {"Content-MD5": "900150983cd24fb0d6963f7d28e17f72"}
    assert spec.json == {"url": "https://audio.example/a.wav"}


@pytest.mark.parametrize("content_md5", [None, False])
def test_create_by_url_without_content_md5(content_md5):
    assert url_spec(content_md5).headers == {}


def test_create_by_url_content_md5_true_is_an_error():
    with pytest.raises(ValueError, match="hex MD5"):
        url_spec(True)


# --- webhook endpoints ------------------------------------------------------------


def test_endpoint_create_body_only_with_what_was_given():
    spec = spec_webhook_endpoint_create("https://cb.example", token=None, crt=None)
    assert (spec.method, spec.path, spec.json) == (
        "POST",
        "/webhook/endpoints",
        {"url": "https://cb.example"},
    )
    spec = spec_webhook_endpoint_create("https://cb.example", token="tok-secret", crt="PEM")
    assert spec.json == {"url": "https://cb.example", "token": "tok-secret", "crt": "PEM"}
    assert "tok-secret" not in repr(spec)


@pytest.mark.parametrize(
    ("value", "body"),
    [
        (None, None),
        (0, {"expire_previous_after": 0}),
        (3600, {"expire_previous_after": 3600}),
        (1.2, {"expire_previous_after": 2}),
        (timedelta(days=1), {"expire_previous_after": 86400}),
    ],
)
def test_secret_rotate_body(value, body):
    spec = spec_webhook_secret_rotate("e-1", expire_previous_after=value)
    assert (spec.method, spec.path, spec.json) == (
        "POST",
        "/webhook/endpoints/e-1/secret/rotate",
        body,
    )
