"""README examples marked `# runnable-example` really run, against a fake API that
answers with the v3 fixtures."""

import re
from pathlib import Path

import httpx
import pytest

from tests.conftest import respond

READMES = [Path(__file__).parents[1] / name for name in ("README.md", "README.pt-BR.md")]
MARK = "# runnable-example"


def examples(readme: Path) -> list[str]:
    blocks = re.findall(r"```python\n(.*?)```", readme.read_text(encoding="utf-8"), re.S)
    return [b for b in blocks if b.startswith(MARK)]


ALL = [(r.name, code) for r in READMES for code in examples(r)]


def fake_api(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith("/auth/token"):
        return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
    if path.endswith("/job/create"):
        return respond("create_upload")
    if "/job/status/" in path:
        return respond("status_completed")
    if "/job/result/" in path:
        csv = request.url.params.get("format") == "csv"
        return respond("result_csv" if csv else "result_completed")
    if "/query/job" in path:
        result = request.url.params.get("result") == "true"
        return respond("query_result_page" if result else "query_status_page")
    if path.endswith("/job"):
        return respond("list_page")
    if "/webhook/endpoints" in path:
        if path.endswith("/secret/rotate"):
            return respond("webhook_secret_rotate")
        if path.endswith("/test"):
            return respond("webhook_test")
        if request.method == "POST":
            return respond("webhook_endpoint_create")
        if request.method == "DELETE":
            return respond("webhook_endpoint_delete")
        last = path.rsplit("/", 1)[-1]
        return respond("webhook_endpoints" if last == "endpoints" else "webhook_endpoint")
    if request.method == "DELETE":
        return respond("delete_ok")
    if "/webhook/validate" in path:
        return respond("webhook_validate")
    if "/webhook/test" in path:
        return respond("webhook_test")
    return httpx.Response(404, json={"message": f"no fake route for {path}"})


@pytest.fixture
def api(monkeypatch, tmp_path):
    transport = httpx.MockTransport(fake_api)
    real_client, real_async = httpx.Client, httpx.AsyncClient

    def client(*args, **kw):
        kw.pop("verify", None)
        return real_client(*args, transport=transport, **kw)

    def async_client(*args, **kw):
        kw.pop("verify", None)
        return real_async(*args, transport=transport, **kw)

    monkeypatch.setattr(httpx, "Client", client)
    monkeypatch.setattr(httpx, "AsyncClient", async_client)
    monkeypatch.setenv("TRD_TOKEN", "token-from-env")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "audio.wav").write_bytes(b"RIFF....WAVE")
    monkeypatch.setattr("cpqd.trd.sdk._base.sleep", lambda s: None)


@pytest.mark.parametrize("readme", READMES, ids=lambda r: r.name)
def test_readme_has_examples(readme):
    assert len(examples(readme)) >= 5


def test_both_readmes_have_the_same_examples():
    english, portuguese = (examples(r) for r in READMES)
    assert len(english) == len(portuguese)


@pytest.mark.parametrize(
    ("name", "code"), ALL, ids=[f"{n}:{c.splitlines()[1][:30]}" for n, c in ALL]
)
def test_readme_example(name, code, api):
    exec(compile(code, name, "exec"), {"__name__": "__readme__"})
