# Signed webhooks

Meterwork tells your system when a monthly statement is published or revised. Each event is a signed HTTPS POST that follows the open [Standard Webhooks](https://www.standardwebhooks.com/) spec, so any of its libraries can check the signature.

**Scope:** synthetic sandbox data on the free-tier demo (Render + Neon). There are no customers and no money. The numbers below come from local runs, GitHub Actions and a smoke test of the free-tier service, not from production traffic.

## Try it in two minutes

1. Open https://meterwork.onrender.com and start a sandbox. The free service sleeps when idle, so the first load can take up to a minute.
2. In **Signed webhooks**, press **Create a test inbox**. This registers a receiver hosted by Meterwork itself and shows its signing secret once.
3. Send usage, then **Generate statement**. Within a few seconds the inbox shows `statement.published` with "Signature valid for this endpoint's secret".
4. Send more usage for the same month and generate again. The inbox shows `statement.revised` with the change in dollars.

To use your own receiver instead, paste its `https://` URL and press **Add endpoint**.

## Events

| Type | When |
|---|---|
| `statement.published` | The first revision of a month's statement is saved. |
| `statement.revised` | A later revision is saved, for example after a late event. Carries the previous revision and the change. |
| `webhook.test` | You pressed **Send test**. |

Example body (`statement.revised`):

```json
{
  "type": "statement.revised",
  "timestamp": "2026-12-29T07:32:00.488629Z",
  "data": {
    "statement_id": "e41fb918-abab-46d2-8d61-fe30de17de28",
    "month": "2026-12",
    "revision": 2,
    "amount_microusd": 4000,
    "total_units": 20,
    "currency": "USD",
    "content_sha256": "51f01d3b8996a67473bc8897fbd29ff43be927f8fad12235a08a7db4745c3379",
    "known_at": "2026-12-29T07:32:00.483426+00:00",
    "previous_revision": 1,
    "change_microusd": 2000
  }
}
```

This one came from a local sandbox run. Amounts are integer micro-dollars (1 USD = 1,000,000), the same unit the ledger uses.

**Written with the statement.** The event row is inserted in the same PostgreSQL transaction as the statement revision (a transactional outbox). If the statement commits, the event exists. If it rolls back, there is no event. A separate dispatcher sends it afterwards.

## Check the signature

Each request carries three headers:

```
webhook-id: msg_9a6a306ec4c25e3150d4181f34bffc18
webhook-timestamp: 1767000000
webhook-signature: v1,<base64 HMAC-SHA256 of "id.timestamp.body">
```

The key is the base64 part of your `whsec_...` secret. Always check the raw body bytes as received, before any JSON parsing.

**Python**, with the reference library (`pip install standardwebhooks`):

```python
from standardwebhooks import Webhook

payload = Webhook(secret).verify(raw_body, request_headers)  # raises if forged, changed or stale
```

Or with no extra dependency, `webhooks.verify(secret, headers, raw_body)` from [webhooks.py](../webhooks.py).

**Node**, with the reference library (`npm install standardwebhooks`), or the dependency-free [examples/verify-webhook.mjs](../examples/verify-webhook.mjs):

```js
import { verifyMeterwork } from './verify-webhook.mjs';

const event = verifyMeterwork(secret, req.headers, rawBody); // throws if forged, changed or stale
```

Both implementations reject a timestamp more than 5 minutes from your clock, so a captured request cannot be replayed later.

**Cross-checked.** For secret `whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw`, id `msg_x`, timestamp `1767000000` and body `{"a":1}`, Meterwork's Python signer and the `standardwebhooks` npm package 1.4.2 both produce `v1,J0+ochz1qNF8eyhl/ow6SGR2AHHYnnpMVKA+bF93HN4=`. That vector is pinned in [tests/test_webhooks.py](../tests/test_webhooks.py) and [tests/test_webhook_signature.mjs](../tests/test_webhook_signature.mjs).

## Delivery rules

- **At least once.** Respond with any 2xx within 5 seconds to acknowledge. A crash between sending and recording can cause one more send. Every attempt and redelivery of a message keeps the same `webhook-id`, so store the ids you have handled and skip repeats.
- **Retries.** After a non-2xx, timeout or connection error, Meterwork retries after about 10 s, 30 s, 2 min, 10 min, 30 min, 1 h and 2 h (each ±20% so receivers are not hit in lockstep). That is 8 attempts over about 3.7 hours.
- **Dead letter and redeliver.** After the last attempt the message is marked dead. **Send again** (or `POST .../redeliver`) gives it 8 more attempts with the same id, up to 64 in total.
- **Redirects are not followed.** A 3xx counts as a failure.
- **Order is not guaranteed.** Use `revision` to tell which statement is newer.

## What a destination may be

Endpoint URLs come from users, so the dispatcher refuses anything that could reach Meterwork's own network:

- `https://` on port 443 only, with no username or password in the URL.
- Every address the host name resolves to must be public. Loopback, private ranges, link-local and cloud metadata (`169.254.169.254`) are refused, as are names like `.local` and `.internal`.
- The connection goes to the address that was checked, so a second DNS answer cannot swap in a private one.
- 3 s to connect, 5 s in total, and only the first 4 KB of the response is read.
- At most 3 endpoints per sandbox.

The test inbox is the one built-in exception: its URL is Meterwork's own public address, so it passes the same checks.

## Separate logins

| Login | Can do | Cannot do |
|---|---|---|
| `meter_api_runtime` (HTTP API) | Register endpoints, list deliveries and redeliver for the account named by the bearer token, through row-level security | Claim or finish deliveries, read another account's endpoints or secrets |
| `meter_dispatch` (dispatcher thread) | Execute exactly two functions: `claim_deliveries` and `finish_delivery` | Read or write any table directly, secrets included |

Both functions are owned by the no-login `meter_control` role with a fixed `pg_catalog` search path. `claim_deliveries` hands out leases with `FOR UPDATE SKIP LOCKED`, so several dispatchers never send the same message at the same time. `finish_delivery` records a result only while the lease it was given is still current. Before the dispatcher starts, the app checks that the dispatch login has exactly those two functions and no table access, and refuses to start it otherwise.

## API

| Method and path | Auth | Purpose |
|---|---|---|
| `POST /api/webhooks` | Bearer | Body `{"url": "https://..."}` or `{"inbox": true}`. Returns the secret once. |
| `GET /api/webhooks` | Bearer | Endpoints with a 10-character secret hint and delivered, pending and dead counts. |
| `POST /api/webhooks/{endpoint_id}/test` | Bearer | Queue a `webhook.test` event (202). |
| `GET /api/webhooks/deliveries` | Bearer | Recent messages with status, attempts and the last result. |
| `POST /api/webhooks/deliveries/{msg_id}/{endpoint_id}/redeliver` | Bearer | Send a message again with the same id (202). |
| `GET /api/webhooks/{endpoint_id}/inbox` | Bearer | The last 50 messages the test inbox received, each checked against the secret. |
| `POST /api/hooks/inbox/{endpoint_id}` | None | The test inbox receiver. Stores what arrives; never trusts it. |
| `GET /internal/webhooks` | None | Dispatcher counters: claimed, delivered, retry, dead, lost leases, errors. |

## Evidence

`python verify_webhooks.py --output <file>` runs 12 checks against a real PostgreSQL database and a real TLS receiver (a local certificate authority from [trustme](https://github.com/python-trio/trustme)). The receiver checks every request with the reference `standardwebhooks` library, not with Meterwork's own code. Result on 29 December 2026: **12 of 12** ([webhooks-2026-12-29.json](webhooks-2026-12-29.json)).

| Check | Result |
|---|---|
| Unsafe destinations (http, metadata, localhost, private range, other port, credentials) | All refused with 422 |
| Event written in the statement's transaction | Same transaction id |
| 500, then a redirect, then 204 | Retried with the same id; redirect not followed |
| A receiver that always fails | Dead after 8 attempts; redelivered with the same id |
| Crash after sending, before recording | Sent once more with the same id; nothing lost |
| 4 dispatchers, 300 messages | Each sent exactly once (claims 80, 70, 80, 70) |
| Another account | Sees and changes nothing |
| Dispatch login | Two functions, no table access |

That run sent 300 messages in 3.18 s (94.5 per second) with a new TLS connection per message, and all 316 requests the receiver got passed the reference library's signature check. It was loopback on one machine with local PostgreSQL 17, so it shows that the leasing works under concurrency, not how fast a hosted service would be. The same script runs on every push in [CI](../.github/workflows/ci.yml); the first run with it, [52477737594](https://github.com/VasilenData/usage-metering-platform/actions/runs/52477737594), passed 12 of 12 alongside 305 Python tests with no failures or skips, and checked the published file above against its own source commit.

**Live.** The [daily smoke test](DEPLOY.md#proof) against https://meterwork.onrender.com registers the test inbox, publishes and revises a statement, and requires both events to arrive with valid signatures. First run on 29 December 2026: 21 of 21 checks ([smoke-2026-12-29.json](live/smoke-2026-12-29.json)).

Tests: [tests/test_webhooks.py](../tests/test_webhooks.py) (signing, URL rules, timeouts, retry schedule) and [tests/test_webhooks_pg.py](../tests/test_webhooks_pg.py) (outbox, leases, row security, logins). A mutation check that breaks eight safety rules one at a time (`SKIP LOCKED` removed, lease token ignored, outbox write dropped, only the first resolved address checked, replay window removed, redirects hidden, and two more) is caught by the tests in all eight cases.

## Limits

- **Sandboxes expire after 1 hour**, and their endpoints, outbox and inbox are deleted with them.
- **The free service sleeps after 15 minutes idle.** Queued retries go out when it wakes, so the 3.7-hour schedule is a minimum, not a promise.
- **No secret rotation endpoint yet.** Verifiers already accept several space-separated signatures, which is how a rotation would be rolled out.
- **Secrets are stored in the database** so they can sign each send. Row security limits them to the owning account; the dispatch login reaches them only inside `claim_deliveries`.
- The implementation and its review are AI-assisted. This is not an external security assessment.

## Run it yourself

With a disposable PostgreSQL database whose name ends in `_test` in `TEST_DATABASE_URL` and `requirements-dev.txt` installed:

```sh
python -m pytest -q tests/test_webhooks.py tests/test_webhooks_pg.py
python verify_webhooks.py --output local-evidence/webhooks.json
node --test tests/test_webhook_signature.mjs
```

To enable the dispatcher on your own deployment, run `bootstrap_runtime.py` with `METER_DISPATCH_PASSWORD` set, then give the app `METER_DISPATCH_DATABASE_URL` (the `meter_dispatch` login) and, for the test inbox, `METER_PUBLIC_URL`.
