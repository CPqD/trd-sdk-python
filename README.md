# Python SDK for CPqD Transcrição de Diálogos (TRD)

`cpqd-trd-sdk` is the Python SDK for the CPqD Transcrição de Diálogos (TRD) API v3:

- synchronous (`TranscriptionClient`) and asynchronous (`AsyncTranscriptionClient`) clients with the same methods;
- waits for results by polling, so the API never has to reach back into your network;
- a fixed token, a token from the license server (renewed automatically), or your own provider;
- responses as pydantic models that tolerate new fields;
- typed errors;
- helpers to receive the result webhook, with signature verification (Standard Webhooks).

It depends only on `httpx` and `pydantic`. Python 3.12 to 3.15.

> [Português](README.pt-BR.md) | Coming from `cpqdtrd` 1.x? See the [migration guide](docs/MIGRATION-1x.md).
> The two packages have different names and can be installed side by side while you migrate.

## Installation

```shell
pip install cpqd-trd-sdk
```

Before the PyPI release, install from the GitHub tag:

```shell
pip install "cpqd-trd-sdk @ git+https://github.com/CPqD/trd-sdk-python.git@v2.0.0a2"
```

## Usage

`base_url` includes the v3 prefix. The token comes from the `token` argument, from a
provider (`auth`) or from the `TRD_TOKEN` environment variable.

```python
# runnable-example
from cpqd.trd.sdk import TranscriptionClient

with TranscriptionClient("https://trd.example.com/trd/v3") as client:  # token in TRD_TOKEN
    with open("audio.wav", "rb") as f:
        job = client.create_job(file=f, config={"recognition": {"tasks": ["emotion"]}})
    result = client.wait_for_result(job.id, timeout=600)
    for segment in result.segments:
        text = segment.alternatives[0].text if segment.alternatives else ""
        print(segment.start, segment.end, segment.speaker, text)
```

Audio by URL (the API downloads the file; `auth_headers` go with the download). To have
the API check the downloaded file, pass its MD5 as `content_md5="<hex digest>"`
(`content_md5=True` computes it only for `file`):

```python
# runnable-example
from cpqd.trd.sdk import TranscriptionClient

with TranscriptionClient("https://trd.example.com/trd/v3", token="...") as client:
    job = client.create_job(
        url="https://files.example.com/audio.wav",
        auth_headers={"Authorization": "Basic ..."},
        tag="batch-12",
    )
    print(job.id, job.status)
```

### Asynchronous client

Same surface, with `await`. Useful to follow many jobs at once without a thread per job:

```python
# runnable-example
import asyncio

from cpqd.trd.sdk import AsyncTranscriptionClient


async def transcribe(paths: list[str]) -> None:
    async with AsyncTranscriptionClient("https://trd.example.com/trd/v3") as client:

        async def one(path: str):
            with open(path, "rb") as f:
                job = await client.create_job(file=f)
            return await client.wait_for_result(job.id, timeout=600)

        for result in await asyncio.gather(*(one(p) for p in paths)):
            print(result.job.id, len(result.segments))


asyncio.run(transcribe(["audio.wav", "audio.wav"]))
```

### Queries

```python
# runnable-example
from datetime import UTC, datetime

from cpqd.trd.sdk import JobStatus, TranscriptionClient

with TranscriptionClient("https://trd.example.com/trd/v3") as client:
    for job in client.iter_jobs(tag="batch-12"):  # every page
        print(job.id, job.status)
    page = client.query_jobs(
        status=[JobStatus.FAILED], start_date=datetime(2026, 12, 1, tzinfo=UTC)
    )
    results = client.query_results(tag=["batch-12"])  # results with the segments
    csv = client.get_result_csv(page.results[0].job.id)
    client.delete_job(page.results[0].job.id)
```

## Authentication

| Option | Use |
|---|---|
| `token="..."` or the `TRD_TOKEN` variable | a token you already have |
| `auth=SLTokenProvider(url, username, password)` | the SDK gets the token from the license server and renews it before it expires |
| `auth=<your provider>` | any object with `get_token()` and `invalidate(token)` |

```python
# runnable-example
from cpqd.trd.sdk import SLTokenProvider, TranscriptionClient

auth = SLTokenProvider("https://sl.example.com:8443", "username", "password")
with TranscriptionClient("https://trd.example.com/trd/v3", auth=auth) as client:
    print(client.list_jobs(limit=10).results)
```

When the API rejects the token (403 `Invalid token`, or a 401 from a gateway), the client
asks the provider for a new one and retries the request once. The token and the password
never show up in `repr`, logs or error messages.

## Errors

Every exception derives from `TRDError`; API error responses derive from `TRDAPIError`
(`status_code`, `message`, `body`).

| Exception | When |
|---|---|
| `TRDAuthError` | token rejected |
| `TRDPermissionError` | feature disabled for the license (403) |
| `TRDNotFoundError` | job or webhook endpoint not found (404) |
| `TRDConflictError` | 409 (job billing still pending; webhook endpoint that already has a secret) |
| `TRDPayloadTooLargeError` | file too large or minutes limit (413) |
| `TRDValidationError` | request rejected by validation (422); details in `errors` |
| `TRDRateLimitError`, `TRDOverloadedError` | 429 and 503; suggested wait in `retry_after` (the 503 `webhook signing not configured` is a plain `TRDAPIError`: a server setting, waiting does not help) |
| `TRDConnectionError` | network failure after the retries |
| `TRDTimeoutError` | `wait_for_result` ran out of time |
| `TRDJobNotCompletedError` | the job ended FAILED, STOPPED or DELETED (`failure_reason`, `failure_code`) |
| `TRDWebhookTokenError`, `TRDWebhookSignatureError` | received webhook with a wrong token or an invalid signature |

Reads and deletes are retried on network errors, 429, 502, 503 and 504 (`retries`,
default 3), honoring `Retry-After`. `delete_job` also retries the 409 the API returns
while the job's billing record is pending, on its own time budget
(`delete_conflict_timeout`, default 30 s of waiting, 0 disables it), independent from
`retries`. **`create_job` is never retried by the SDK**: retrying could create the job
twice.

```python
# runnable-example
from cpqd.trd.sdk import TranscriptionClient, TRDOverloadedError

with TranscriptionClient("https://trd.example.com/trd/v3") as client:
    try:
        job = client.create_job(file=open("audio.wav", "rb"))
    except TRDOverloadedError as exc:
        print("queue full; try again in", exc.retry_after, "s")
```

## Webhook

Polling (`wait_for_result`) is the simplest way to get results and works behind NAT.
Use the webhook when your service can receive HTTPS calls from the API and you prefer
not to poll: when a job ends (COMPLETED or FAILED), the API sends
`POST {callback_url}/{job_id}` with the same body as `get_result` plus the `token` you
registered.

### How it works

1. **Register a token** for the URL with `webhook_validate`, once, when your service
   starts. The API first checks that it reaches the URL; only then does it store the
   token (and the certificate, if you send one). If it cannot reach the URL, the call
   returns `reachable=False` and **nothing is stored**: deliveries then go without a
   token. The registration is per license and per `host:port` (not per path): every
   URL on the same host and port shares one token, and registering again replaces it.
2. **Test the delivery** with `webhook_test` (optional): the API posts a sample result
   (tag `webhook-test`) to your URL along the same path a real job takes (token,
   certificate, firewall, your handler) and tells you what happened. Not available on
   TRD 3.14, which answers 404.
3. **Create jobs** with `callback_urls` (up to 12 URLs, HTTPS only).
4. **Receive** the result in your service and check it with `parse_webhook`.

What your endpoint must handle:

- **Answer 2xx quickly** and process afterwards. Any other answer (including 3xx: the
  API does not follow redirects), or no answer within 120 s, is a failed attempt.
- **Retries:** up to 12 attempts, up to 2 minutes apart. After the last one the API
  stores the failure in the job's `callback_failure_reason` (for example
  `https://my-host.example.com/trd: http_500`). The result is still available through
  `get_result`, so keep polling as a fallback.
- **The same result can arrive more than once:** make the handler idempotent by
  `job.id`.
- **FAILED jobs also trigger the webhook:** check `payload.job.status`.
- **Security:** the token is a shared secret sent in the body. Generate a long random
  one (`secrets.token_urlsafe(32)`), keep it out of logs and use HTTPS. With a
  self-signed certificate, register its PEM in `crt`: the API then trusts only that
  certificate for your host. Better yet, use [signed webhooks](#signed-webhooks).

### Registering and creating jobs

```python
# runnable-example
import secrets

from cpqd.trd.sdk import TranscriptionClient

CALLBACK_URL = "https://my-host.example.com/trd"  # public address the API can reach
WEBHOOK_TOKEN = secrets.token_urlsafe(32)  # in practice, read it from your secret store

with TranscriptionClient("https://trd.example.com/trd/v3") as client:
    # once, when your service starts (crt="-----BEGIN CERTIFICATE-----..." if self-signed)
    if not client.webhook_validate(CALLBACK_URL, token=WEBHOOK_TOKEN).reachable:
        print("the API cannot reach the URL: token not registered; check the firewall")
    test = client.webhook_test(CALLBACK_URL)  # optional; 404 on TRD 3.14
    print("test delivery:", test.outcome, test.status_code)

    with open("audio.wav", "rb") as f:
        job = client.create_job(file=f, callback_urls=[CALLBACK_URL])
    print(job.id, "result goes to", f"{CALLBACK_URL}/{job.id}")
```

### Receiving in your service

With FastAPI (any framework works: `parse_webhook` takes the raw body):

```python
import os
import queue

from fastapi import FastAPI, HTTPException, Request

from cpqd.trd.sdk import JobStatus, TRDWebhookTokenError
from cpqd.trd.sdk.webhook import parse_webhook

app = FastAPI()
WEBHOOK_TOKEN = os.environ["TRD_WEBHOOK_TOKEN"]
results: queue.Queue = queue.Queue()  # processed by a worker of yours
seen: set[str] = set()  # in production, a table or cache shared by your instances


@app.post("/trd/{job_id}")
async def trd_result(job_id: str, request: Request) -> dict:
    try:
        payload = parse_webhook(await request.body(), expected_token=WEBHOOK_TOKEN)
    except TRDWebhookTokenError:
        raise HTTPException(401) from None  # not sent by the TRD
    except ValueError:
        raise HTTPException(400) from None  # not a valid result
    if payload.job.id != job_id or payload.job.tag == "webhook-test":
        return {}  # sample from webhook_test, or a URL mismatch: nothing to do
    if payload.job.id in seen:
        return {}  # repeated delivery
    seen.add(payload.job.id)
    if payload.job.status is JobStatus.FAILED:
        print("job failed:", payload.job.failure_code, payload.job.failure_reason)
    else:
        results.put(payload)  # answer now, process later
    return {}
```

### Receiving in tests and scripts

`WebhookReceiver` runs a small server on a thread (standard library only) and lets
you wait for a job's result. For HTTPS, pass the `ssl.SSLContext` of your
certificate: the SDK does not generate certificates.

```python
import ssl

from cpqd.trd.sdk import TranscriptionClient
from cpqd.trd.sdk.webhook import WebhookReceiver

tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
tls.load_cert_chain("server.crt", "server.key")
token = "a-long-random-token"
public_url = "https://my-host.example.com:8443"  # where the API reaches this machine

with (
    TranscriptionClient("https://trd.example.com/trd/v3") as client,
    WebhookReceiver("0.0.0.0", 8443, expected_token=token, ssl_context=tls) as receiver,
):
    with open("server.crt") as crt:
        client.webhook_validate(public_url, token=token, crt=crt.read())
    with open("audio.wav", "rb") as f:
        job = client.create_job(file=f, callback_urls=[public_url])
    payload = receiver.wait(job.id, timeout=600)
    print(payload.job.status, len(payload.segments))
```

### Signed webhooks

An endpoint registered with `webhook_endpoint_create` gets a signing secret
(`whsec_...`) generated by the TRD, and every delivery to it is signed following
[Standard Webhooks](https://www.standardwebhooks.com/) v1:

> **Server version.** Signed webhooks need a TRD release newer than 3.14. On TRD 3.14
> the `webhook_endpoint*` methods raise `TRDNotFoundError` (404) and deliveries carry no
> signature headers, so `parse_webhook(secret=...)` raises `TRDWebhookSignatureError` and
> `WebhookReceiver(secret=...)` answers 401 to every delivery. Until your server supports
> it, keep receiving without `secret` (token check only).

| Header | Value |
|---|---|
| `webhook-id` | the job id, the same on every retry: deduplicate by it |
| `webhook-timestamp` | Unix seconds of the attempt |
| `webhook-signature` | `v1,<base64 HMAC-SHA256>` of `{id}.{timestamp}.{raw body}`; two, space-separated, while a rotation is in progress |

The endpoint is per license and `host:port`, like `webhook_validate`; an endpoint
registered there and without a secret gets one, keeping its token and certificate.
During the v3 the body still carries the `token` you registered, so you can check both.

**The secret is returned only once**, by `webhook_endpoint_create` and
`webhook_secret_rotate`: store it in your secret store right away.

```python
# runnable-example
from datetime import timedelta

from cpqd.trd.sdk import TranscriptionClient

CALLBACK_URL = "https://my-host.example.com/trd"

with TranscriptionClient("https://trd.example.com/trd/v3") as client:
    created = client.webhook_endpoint_create(CALLBACK_URL)  # TRDConflictError if it has one
    print("store it now:", created.id, created.secret[:6] + "...")
    print(client.webhook_endpoint_test(created.id).outcome)  # signed sample delivery
    for endpoint in client.webhook_endpoints():
        print(endpoint.id, endpoint.url, endpoint.signed, endpoint.token_set)

    # later: new secret; the previous one keeps signing for a day (0 if it leaked)
    rotated = client.webhook_secret_rotate(created.id, expire_previous_after=timedelta(days=1))
    print("old secret valid until", rotated.previous_expires_at)
    # client.webhook_endpoint_delete(created.id) -> deliveries go unsigned and without token
```

Check the signature with `parse_webhook(body, headers, secret=...)`. It verifies the
headers **before** reading the body (an unsigned or tampered delivery raises
`TRDWebhookSignatureError`), rejects timestamps more than `tolerance` seconds (300)
away from now, and returns the payload with `payload.webhook_id`. The signature covers
the bytes as sent: pass the **raw** body (`await request.body()`), never a re-serialized
JSON. While you rotate, pass both secrets (`secret=[new, old]`). `verify_signature` does
only the check and returns the `webhook-id`.

```python
import os

from fastapi import FastAPI, HTTPException, Request

from cpqd.trd.sdk import TRDWebhookSignatureError, TRDWebhookTokenError
from cpqd.trd.sdk.webhook import parse_webhook

app = FastAPI()
WEBHOOK_SECRET = os.environ["TRD_WEBHOOK_SECRET"]  # whsec_..., from your secret store
WEBHOOK_TOKEN = os.environ["TRD_WEBHOOK_TOKEN"]
seen: set[str] = set()  # in production, a table or cache shared by your instances


@app.post("/trd/{job_id}")
async def trd_result(job_id: str, request: Request) -> dict:
    try:
        payload = parse_webhook(
            await request.body(),  # raw body: the signature covers these bytes
            request.headers,
            secret=WEBHOOK_SECRET,
            expected_token=WEBHOOK_TOKEN,  # optional: the token still comes in v3
        )
    except (TRDWebhookSignatureError, TRDWebhookTokenError):
        raise HTTPException(401) from None
    except ValueError:
        raise HTTPException(400) from None
    if payload.webhook_id in seen:
        return {}  # repeated delivery (same webhook-id on every retry)
    seen.add(payload.webhook_id)
    ...  # answer now, process later
    return {}
```

`WebhookReceiver` checks it too: with `secret=...` a delivery without a valid signature
gets 401 and is not recorded.

```python
from cpqd.trd.sdk.webhook import WebhookReceiver

with WebhookReceiver("0.0.0.0", 8443, secret="whsec_...", ssl_context=tls) as receiver:
    payload = receiver.wait(job.id, timeout=600)
    print(payload.webhook_id, payload.job.status)
```

## Development

```shell
uv run --extra test pytest
uv run ruff format --check . && uv run ruff check . && uv run ty check src
```

The tests use real v3 responses in `tests/fixtures/v3/`, recorded by the
`apps/transcription-api/tests/api/test_sdk_fixtures.py` test of the TRD repository
(`UPDATE_SDK_FIXTURES=1`; `tests/fixtures/split_fixtures.py` writes one file per response).

## License

Apache 2.0.
