"""v3 webhook: the API sends `POST {callback_url}/{job_id}` with the job result and the
token registered via `/webhook/validate` in the body (no HMAC signature).

- `parse_webhook`: validates the body and checks the token; use it in your own
  service's endpoint (FastAPI, Flask, Django...).
- `WebhookReceiver`: a small server, standard library only, for tests, benchmarks and
  scripts. In production, prefer your own endpoint with `parse_webhook`.

The SDK does not generate certificates: for HTTPS, pass the `ssl.SSLContext` of your
certificate."""

from __future__ import annotations

import hmac
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType

from pydantic import ValidationError

from cpqd.trd.sdk.exceptions import TRDWebhookTokenError
from cpqd.trd.sdk.models import WebhookPayload

MAX_BODY = 64 * 1024 * 1024
# Per-connection socket timeout: a client that connects and stays silent (no TLS
# ClientHello, no request) only holds its own handler thread, and only this long.
CONNECTION_TIMEOUT = 30.0


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def get_request(self):
        conn, addr = self.socket.accept()
        conn.settimeout(CONNECTION_TIMEOUT)
        return conn, addr


def parse_webhook(body: bytes, *, expected_token: str | None = None) -> WebhookPayload:
    """Webhook body -> `WebhookPayload`. With `expected_token`, the token in the body
    must match (constant-time comparison), otherwise `TRDWebhookTokenError`. A body
    that is not a valid result raises `ValueError`."""
    try:
        payload = WebhookPayload.model_validate(json.loads(body))
    except (json.JSONDecodeError, UnicodeDecodeError, ValidationError) as exc:
        raise ValueError(f"invalid webhook body: {exc}") from None
    if expected_token is not None and not hmac.compare_digest(
        (payload.token or "").encode(), expected_token.encode()
    ):
        raise TRDWebhookTokenError("webhook token does not match")
    return payload


class WebhookReceiver:
    """Receives webhooks on a thread. `url` is the base to register in `callback_urls`
    (any path below it works: the last segment is the job id).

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
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._expected_token = expected_token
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
                    payload = parse_webhook(body, expected_token=receiver._expected_token)
                except TRDWebhookTokenError:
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
