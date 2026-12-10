"""Authentication: the client asks a provider for the token on every request.

- `StaticToken`: a ready token.
- `SLTokenProvider`: username and password on the license server (SL), which returns
  the token; cached and renewed before it expires.
- Any object with `get_token()` and `invalidate()` works (e.g. one that signs test
  tokens).

The token and the password never show up in `repr`, logs or error messages."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Protocol, runtime_checkable

import httpx

from cpqd.trd.sdk.exceptions import TRDAuthError, TRDConnectionError


@runtime_checkable
class TokenProvider(Protocol):
    def get_token(self) -> str:
        """The token to send (with or without the "Bearer " prefix)."""
        ...

    def invalidate(self, token: str) -> None:
        """Called with the token the API rejected: the next `get_token` gets a new one.
        A provider that has already renewed (another request saw the same rejection)
        keeps its current token."""
        ...


class StaticToken:
    """A fixed token. `invalidate` does nothing: the same token is sent again."""

    def __init__(self, token: str) -> None:
        self._token = token

    def get_token(self) -> str:
        return self._token

    def invalidate(self, token: str | None = None) -> None:
        pass

    def __repr__(self) -> str:
        return "StaticToken(***)"


class SLTokenProvider:
    """Token from the license server: `POST {url}/auth/token` with basic authentication
    (username and password), response `{"access_token": ..., "expires_in": s}`.

    Caches the token and asks for a new one when less than `margin` seconds are left.
    Thread-safe: several threads asking at the same time make a single POST."""

    def __init__(
        self,
        url: str,
        username: str,
        password: str,
        *,
        verify: bool | str = True,
        margin: float = 60.0,
        timeout: float = 10.0,
        http_client: httpx.Client | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._url = url.rstrip("/") + "/auth/token"
        self._auth = httpx.BasicAuth(username, password)
        self._username = username
        self._margin = margin
        self._clock = clock
        self._http = http_client or httpx.Client(verify=verify, timeout=timeout)
        self._lock = threading.Lock()
        self._token: str | None = None
        self._refresh_at = 0.0

    def needs_refresh(self) -> bool:
        return self._token is None or self._clock() >= self._refresh_at

    def get_token(self) -> str:
        with self._lock:
            if self.needs_refresh():
                self._refresh()
            assert self._token is not None
            return self._token

    def invalidate(self, token: str | None = None) -> None:
        with self._lock:
            if token is None or token == self._token:
                self._token = None

    def close(self) -> None:
        self._http.close()

    def _refresh(self) -> None:
        try:
            response = self._http.post(self._url, auth=self._auth)
        except httpx.TransportError as exc:
            raise TRDConnectionError(f"license server unreachable: {exc}") from None
        if response.status_code != 200:
            raise TRDAuthError(response.status_code, "license server rejected the credentials")
        try:
            body = response.json()
            token = body["access_token"]
            expires_in = body.get("expires_in")
            lifetime = float(expires_in) if expires_in is not None else None
        except (ValueError, KeyError, TypeError, AttributeError):
            raise TRDAuthError(
                response.status_code, "license server answered without a valid access_token"
            ) from None
        if not isinstance(token, str) or not token:
            raise TRDAuthError(response.status_code, "license server answered an empty token")
        self._token = token
        if lifetime is None:
            # no expiry: keep it until the API rejects it (invalidate)
            self._refresh_at = float("inf")
        else:
            # renew `margin` seconds early, but keep at least half of the lifetime: a
            # short-lived token must not cost one license-server call per request
            self._refresh_at = self._clock() + max(lifetime - self._margin, lifetime / 2)

    def __repr__(self) -> str:
        return f"SLTokenProvider(url={self._url!r}, username={self._username!r})"
