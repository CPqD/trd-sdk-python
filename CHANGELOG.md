# Changelog

## 2.0.0a2 (unreleased)

- Signed webhooks ([Standard Webhooks](https://www.standardwebhooks.com/) v1):
  `verify_signature`, `parse_webhook(body, headers, secret=..., tolerance=300)` (verifies
  before parsing; the payload exposes `webhook_id`), `WebhookReceiver(secret=...)`
  (401 on a missing or invalid signature) and the new `TRDWebhookSignatureError`.
  Without `secret`, `parse_webhook` behaves as before.
- Webhook endpoints resource (`/webhook/endpoints`) on both clients:
  `webhook_endpoint_create`, `webhook_endpoints`, `webhook_endpoint`,
  `webhook_endpoint_delete`, `webhook_secret_rotate` and `webhook_endpoint_test`, with
  the models `WebhookEndpoint`, `WebhookEndpointCreated` and `WebhookSecretRotated`
  (secrets hidden from `repr`). The 503 `webhook signing not configured` is raised as
  `TRDAPIError`, not `TRDOverloadedError`.
- Signed webhooks and the endpoints resource need a TRD release newer than 3.14; on
  3.14 the endpoint methods get 404 and deliveries are unsigned (see the README).
- `create_job(url=..., content_md5="<hex>")` now sends the `Content-MD5` header (it was
  silently dropped); `content_md5=True` with `url` raises `ValueError`.
- The 409 of `delete_job` (job billing pending) is retried on its own time budget, the
  new client parameter `delete_conflict_timeout` (default 30 s of waiting; 0 disables
  it), honoring `Retry-After`, independently from `retries`.
- `parse_webhook`, `WebhookReceiver` and `verify_signature` are also exported from
  `cpqd.trd.sdk`.

## 2.0.0a1 (2026-12-10)

Full rewrite. The package is now `cpqd-trd-sdk` (import `cpqd.trd.sdk`) and can be
installed side by side with `cpqdtrd` 1.x, which stays on the `v1` branch and the
`v1.2.0` tag. See `docs/MIGRATION-1x.md`.

## 1.2.0

Last `cpqdtrd` release (`v1` branch).
