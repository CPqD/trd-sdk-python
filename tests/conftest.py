import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

FIXTURES = Path(__file__).parent / "fixtures" / "v3"
BASE_URL = "https://trd.test/trd/v3"


def fixture(name: str) -> dict[str, Any]:
    """A v3 response recorded by the monorepo API: `{status_code, headers, body}`."""
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def fixture_names() -> list[str]:
    return sorted(p.stem for p in FIXTURES.glob("*.json"))


def respond(name: str, **headers: str) -> httpx.Response:
    """`httpx.Response` built from a fixture."""
    data = fixture(name)
    body = data["body"]
    all_headers = {**data["headers"], **headers}
    if isinstance(body, str):
        return httpx.Response(data["status_code"], text=body, headers=all_headers)
    return httpx.Response(data["status_code"], json=body, headers=all_headers)


Handler = Callable[[httpx.Request], httpx.Response]


def mock_http(handler: Handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), base_url=BASE_URL)


def mock_async_http(handler: Handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=BASE_URL)


class Recorder:
    """Handler that returns responses in sequence and records the requests."""

    def __init__(self, *responses: httpx.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if len(self.responses) == 1:
            return self.responses[0]
        return self.responses.pop(0)


@pytest.fixture
def no_sleep(monkeypatch) -> list[float]:
    """Retry pauses recorded instead of slept."""
    slept: list[float] = []
    monkeypatch.setattr("cpqd.trd.sdk._base.sleep", slept.append, raising=False)
    return slept
