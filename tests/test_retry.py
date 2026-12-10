import httpx
import pytest

from cpqd.trd.sdk._base import (
    RetryPolicy,
    build_create_json,
    build_create_multipart,
    build_webhook_validate,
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
