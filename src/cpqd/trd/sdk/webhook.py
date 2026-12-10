"""v3 webhook: the API sends `POST {callback_url}/{job_id}` with the job result in the
body, plus the token registered via `/webhook/validate` (or `webhook_endpoint_create`).

Signed webhooks ([Standard Webhooks](https://www.standardwebhooks.com/) v1): an
endpoint created with `webhook_endpoint_create` has a signing secret (`whsec_...`) and
every delivery to it carries the headers

- `webhook-id`: the job id, the same on every retry (deduplicate by it);
- `webhook-timestamp`: Unix seconds of the attempt;
- `webhook-signature`: `v1,<base64(HMAC-SHA256(key, "{id}.{timestamp}.{body}"))>`,
  space-separated, one per active secret (two during a rotation).

Endpoints without a secret get no signature headers: only the token in the body.

- `verify_signature`: checks those headers against the raw body.
- `parse_webhook`: verifies the signature (with `secret`), validates the body and
  checks the token; use it in your own service's endpoint (FastAPI, Flask, Django...).
- `WebhookReceiver`: a small server, standard library only, for tests, benchmarks and
  scripts. In production, prefer your own endpoint with `parse_webhook`.

The SDK does not generate certificates: for HTTPS, pass the `ssl.SSLContext` of your
certificate."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import ssl
import threading
import time
from collections.abc import Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType

from pydantic import ValidationError

from cpqd.trd.sdk.exceptions import TRDWebhookSignatureError, TRDWebhookTokenError
from cpqd.trd.sdk.models import WebhookPayload

MAX_BODY = 64 * 1024 * 1024
# Per-connection socket timeout: a client that connects and stays silent (no TLS
# ClientHello, no request) only holds its own handler thread, and only this long.
CONNECTION_TIMEOUT = 30.0
# Maximum distance, in seconds, between the signature timestamp and now (replay
# protection); the Standard Webhooks default.
TOLERANCE = 300.0
SECRET_PREFIX = "whsec_"


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def get_request(self):
        conn, addr = self.socket.accept()
        conn.settimeout(CONNECTION_TIMEOUT)
        return conn, addr


def _key(secret: str) -> bytes:
    try:
        return base64.b64decode(secret.removeprefix(SECRET_PREFIX), validate=True)
    except (binascii.Error, ValueError):
        # never the secret in the message
        raise ValueError("invalid webhook secret: expected whsec_<base64>") from None


def _keys(secret: str | Sequence[str]) -> list[bytes]:
    secrets = [secret] if isinstance(secret, str) else list(secret)
    if not secrets or not all(secrets):
        raise ValueError("pass the webhook secret (whsec_...)")
    return [_key(s) for s in secrets]


def _signature(key: bytes, msg_id: str, timestamp: str, body: bytes) -> bytes:
    content = f"{msg_id}.{timestamp}.".encode() + body
    return base64.b64encode(hmac.new(key, content, hashlib.sha256).digest())


def verify_signature(
    body: bytes,
    headers: Mapping[str, str],
    secret: str | Sequence[str],
    *,
    tolerance: float = TOLERANCE,
    now: float | None = None,
) -> str:
    """Check the Standard Webhooks signature of a delivery and return its
    `webhook-id` (the job id).

    `body` is the raw body, exactly as received (never a re-serialized JSON); header
    names are case-insensitive. `secret` is the endpoint secret (`whsec_...`), or
    several to accept any of them (e.g. your own rotation window). `now` (Unix
    seconds) defaults to the current time.

    Raises `TRDWebhookSignatureError` when the headers are missing or malformed, the
    timestamp is more than `tolerance` seconds from `now`, or no `v1` signature
    matches any of the secrets. An empty or malformed secret raises `ValueError`."""
    keys = _keys(secret)
    lower = {str(k).lower(): v for k, v in headers.items()}
    msg_id = lower.get("webhook-id")
    timestamp = lower.get("webhook-timestamp")
    signatures = lower.get("webhook-signature")
    if not msg_id or not timestamp or not signatures:
        raise TRDWebhookSignatureError("missing webhook signature headers")
    try:
        sent_at = int(timestamp)
    except ValueError:
        raise TRDWebhookSignatureError("invalid webhook-timestamp") from None
    current = time.time() if now is None else now
    if abs(current - sent_at) > tolerance:
        raise TRDWebhookSignatureError("webhook-timestamp outside the tolerance")
    received = [
        entry.split(",", 1)[1].encode() for entry in signatures.split() if entry.startswith("v1,")
    ]
    if not received:
        raise TRDWebhookSignatureError("no v1 webhook signature")
    expected = [_signature(key, msg_id, timestamp, body) for key in keys]
    # every comparison runs (no early exit): the time does not depend on which matched
    matched = False
    for mine in expected:
        for theirs in received:
            matched |= hmac.compare_digest(mine, theirs)
    if not matched:
        raise TRDWebhookSignatureError("webhook signature does not match")
    return msg_id


def parse_webhook(
    body: bytes,
    headers: Mapping[str, str] | None = None,
    *,
    expected_token: str | None = None,
    secret: str | Sequence[str] | None = None,
    tolerance: float = TOLERANCE,
) -> WebhookPayload:
    """Webhook body -> `WebhookPayload`.

    With `secret` (the endpoint's `whsec_...`, or several), the request `headers` are
    required and the signature is verified (`verify_signature`) before the body is
    even parsed: a missing or invalid signature raises `TRDWebhookSignatureError`, and
    the returned payload carries the `webhook_id`. Pass the raw body, as received.

    With `expected_token`, the token in the body must match (constant-time
    comparison), otherwise `TRDWebhookTokenError`. A body that is not a valid result
    raises `ValueError`."""
    webhook_id = None
    if secret is not None:
        webhook_id = verify_signature(body, headers or {}, secret, tolerance=tolerance)
    try:
        payload = WebhookPayload.model_validate(json.loads(body))
    except (json.JSONDecodeError, UnicodeDecodeError, ValidationError) as exc:
        raise ValueError(f"invalid webhook body: {exc}") from None
    if expected_token is not None and not hmac.compare_digest(
        (payload.token or "").encode(), expected_token.encode()
    ):
        raise TRDWebhookTokenError("webhook token does not match")
    payload._webhook_id = webhook_id
    return payload


class WebhookReceiver:
    """Receives webhooks on a thread. `url` is the base to register in `callback_urls`
    (any path below it works: the last segment is the job id).

    With `secret` (the endpoint's `whsec_...`, or several), every delivery must carry
    a valid signature (see `verify_signature`, with `tolerance`): otherwise the
    receiver answers 401 and drops it. With `expected_token`, a wrong token also gets
    401.

    `url` is the local bind address; register the address the API can reach (your
    public host and port), which is often different.

    ```python
    with WebhookReceiver("0.0.0.0", 8080, expected_token="...") as receiver:
        public_url = "https://my-host.example.com:8080"
        job = client.create_job(file=f, callback_urls=[public_url])
        payload = receiver.wait(job.id, timeout=600)
    ```
    """

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 0,
        *,
        expected_token: str | None = None,
        secret: str | Sequence[str] | None = None,
        tolerance: float = TOLERANCE,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        if secret is not None:
            _keys(secret)  # a malformed secret fails here, not as a 401 per delivery
        self._expected_token = expected_token
        self._secret = secret
        self._tolerance = tolerance
        self._cond = threading.Condition()
        self._received: dict[str, WebhookPayload] = {}
        self.payloads: list[WebhookPayload] = []
        self._server = _Server((host, port), self._handler())
        if ssl_context is not None:
            # The handshake happens on the first read, in the connection's handler
            # thread, not in the accept loop: a silent client cannot block the server.
            self._server.socket = ssl_context.wrap_socket(
                self._server.socket, server_side=True, do_handshake_on_connect=False
            )
        self._scheme = "https" if ssl_context is not None else "http"
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"{self._scheme}://{host}:{port}"

    def start(self) -> WebhookReceiver:
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="trd-webhook", daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._thread is not None:  # shutdown() waits for a serve loop that is running
            self._server.shutdown()
            self._thread.join()
            self._thread = None
        self._server.server_close()

    def __enter__(self) -> WebhookReceiver:
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()

    def wait(self, job_id: str, timeout: float) -> WebhookPayload:
        """The job payload, waiting up to `timeout` seconds (`TimeoutError`)."""
        with self._cond:
            if not self._cond.wait_for(lambda: job_id in self._received, timeout):
                raise TimeoutError(f"webhook for job {job_id} did not arrive within {timeout} s")
            return self._received[job_id]

    def _accept(self, payload: WebhookPayload) -> None:
        with self._cond:
            self.payloads.append(payload)
            self._received[payload.job.id] = payload
            self._cond.notify_all()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = -1
                if length < 0:
                    self._reply(400)
                    return
                if length > MAX_BODY:
                    self._reply(413)
                    return
                body = self.rfile.read(length)
                try:
                    payload = parse_webhook(
                        body,
                        dict(self.headers.items()),
                        expected_token=receiver._expected_token,
                        secret=receiver._secret,
                        tolerance=receiver._tolerance,
                    )
                except (TRDWebhookSignatureError, TRDWebhookTokenError):
                    self._reply(401)
                    return
                except ValueError:
                    self._reply(400)
                    return
                receiver._accept(payload)
                self._reply(200)

            def do_GET(self) -> None:
                self._reply(405)

            def _reply(self, status: int) -> None:
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass  # no per-request log (the body may hold customer data)

        return Handler
