import base64
import threading

import httpx
import pytest

from cpqd.trd.sdk._base import authorization_header, resolve_auth
from cpqd.trd.sdk.auth import SLTokenProvider, StaticToken, TokenProvider
from cpqd.trd.sdk.exceptions import TRDAuthError

SL = "https://sl.example:8443"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeSL:
    """Fake license server: records the requests and hands out numbered tokens."""

    def __init__(self, expires_in: int = 3600, status: int = 200) -> None:
        self.requests: list[httpx.Request] = []
        self.expires_in = expires_in
        self.status = status
        self.lock = threading.Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.requests.append(request)
            n = len(self.requests)
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "bad credentials"})
        return httpx.Response(200, json={"access_token": f"tok-{n}", "expires_in": self.expires_in})


def sl_provider(fake: FakeSL, clock: Clock | None = None, **kw) -> SLTokenProvider:
    return SLTokenProvider(
        SL,
        "user",
        "secret-password",
        http_client=httpx.Client(transport=httpx.MockTransport(fake)),
        clock=clock or Clock(),
        **kw,
    )


def test_static_token():
    provider = StaticToken("abc")
    assert isinstance(provider, TokenProvider)
    assert provider.get_token() == "abc"
    provider.invalidate()  # no effect
    assert provider.get_token() == "abc"


def test_sl_fetches_and_caches():
    fake = FakeSL()
    provider = sl_provider(fake)
    assert provider.get_token() == "tok-1"
    assert provider.get_token() == "tok-1"
    [request] = fake.requests
    assert (request.method, str(request.url)) == ("POST", f"{SL}/auth/token")
    expected = base64.b64encode(b"user:secret-password").decode()
    assert request.headers["Authorization"] == f"Basic {expected}"


def test_sl_renews_before_expiry():
    fake, clock = FakeSL(expires_in=600), Clock()
    provider = sl_provider(fake, clock, margin=60)
    assert provider.get_token() == "tok-1"
    clock.now += 539
    assert not provider.needs_refresh()
    assert provider.get_token() == "tok-1"
    clock.now += 2  # less than 60 s left
    assert provider.needs_refresh()
    assert provider.get_token() == "tok-2"


def test_sl_invalidate_forces_new_token():
    fake = FakeSL()
    provider = sl_provider(fake)
    provider.get_token()
    provider.invalidate()
    assert provider.needs_refresh()
    assert provider.get_token() == "tok-2"


def test_sl_thread_safe():
    fake = FakeSL()
    provider = sl_provider(fake)
    tokens: list[str] = []
    threads = [
        threading.Thread(target=lambda: tokens.append(provider.get_token())) for _ in range(10)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert tokens == ["tok-1"] * 10
    assert len(fake.requests) == 1


def test_sl_rejected_credentials():
    provider = sl_provider(FakeSL(status=401))
    with pytest.raises(TRDAuthError) as exc:
        provider.get_token()
    assert "secret-password" not in str(exc.value)


def test_trd_token_from_environment(monkeypatch):
    monkeypatch.setenv("TRD_TOKEN", "from-env")
    provider = resolve_auth(None, None)
    assert provider is not None and provider.get_token() == "from-env"


def test_no_token_no_environment(monkeypatch):
    monkeypatch.delenv("TRD_TOKEN", raising=False)
    assert resolve_auth(None, None) is None


def test_explicit_token_wins_over_environment(monkeypatch):
    monkeypatch.setenv("TRD_TOKEN", "from-env")
    provider = resolve_auth("explicit", None)
    assert provider is not None and provider.get_token() == "explicit"


def test_token_and_auth_together_is_an_error():
    with pytest.raises(ValueError):
        resolve_auth("abc", StaticToken("def"))


def test_authorization_header():
    assert authorization_header(StaticToken("abc")) == {"Authorization": "Bearer abc"}
    assert authorization_header(StaticToken("Bearer abc")) == {"Authorization": "Bearer abc"}
    assert authorization_header(None) == {}


def test_secrets_out_of_repr():
    fake = FakeSL()
    provider = sl_provider(fake)
    provider.get_token()
    static = StaticToken("super-secret-token")
    for text in (repr(provider), str(provider), repr(static), str(static)):
        assert "secret-password" not in text
        assert "tok-1" not in text
        assert "super-secret-token" not in text
