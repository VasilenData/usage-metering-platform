# Meterwork

![Meterwork: a changed charge, fully explained. Read-only demo with synthetic billing data.](project-cover.svg)

**A usage-billing API that can explain any changed charge, down to the event and the price known at the time.**

Retries, late events and corrections make API usage bills change. Meterwork records usage that can't be edited, prices it with effective-dated rates, and publishes each statement as a new revision that traces back to its events.

[![live smoke](https://github.com/VasilenData/usage-metering-platform/actions/workflows/live-smoke.yml/badge.svg)](https://github.com/VasilenData/usage-metering-platform/actions/workflows/live-smoke.yml)

**Live API:** https://meterwork.onrender.com (free tier; the first request after idle can take up to a minute) · [deploy notes](docs/DEPLOY.md)

[View the result](https://vasilendata.github.io/usage-metering-platform/#reconciliation) · [First-use guide](https://vasilendata.github.io/usage-metering-platform/start/) · [Full evidence](docs/DETAILS.md)

## Result

- **Tells your system when a bill changes.** Publishing or revising a statement sends a signed webhook (the open [Standard Webhooks](https://www.standardwebhooks.com/) format), written in the same database transaction as the statement. Failed sends retry for about 3.7 hours, then wait in a dead-letter state until resent. Against a real TLS receiver that checks every request with the reference library: **12 of 12 checks**, and 4 dispatchers sent 300 messages each exactly once. Try it live with the built-in test inbox ([webhooks](docs/WEBHOOKS.md)).
- **Found the throughput ceiling and lifted it 2.7x.** A stepped load test capped out at **120 requests/s**. More cores and no-flush commits did not move it: the API opened about 3 new database connections per request. Reusing connections raised the ceiling to **320 requests/s** in both runs, p95 under 20 ms. Past the ceiling the API now turns extra requests away with a fast 503: at 480 requests/s, p95 **44 ms instead of about 2 s** ([capacity](docs/CAPACITY.md)).
- **Batch ingestion: 13.7x the event throughput.** `POST /api/usage/batch` takes up to 100 events in one transaction: all are stored or none, a bad event is named by its position, and a retried batch is charged once. On one local worker, batches of 100 carried **3,368 events/s against 246/s** one at a time, with **90 of 90 checks** (every replay a duplicate, independent SQL totals exact). 37 tests; 8 of 8 seeded faults caught ([batch](docs/BATCH.md)).
- **Found and fixed a quota bug.** A per-process quota let one account double its allowance across two API workers. I moved admission into PostgreSQL, then killed a worker after a confirmed commit and retried through the survivor: **32 checks pass**. A separate 30-second load ran **350 requests across two workers with no HTTP errors, p95 199 ms** ([proof](docs/MULTIWORKER.md)).
- **A late correction is explained, not hidden.** The previous revision stays; the change is broken down to a **-150-cent invoice change** and a **+1,500 microUSD rounding residual** (14 checks, [details](docs/FINANCE_BRIDGE.md)).
- **A locked database fails safely.** Locked writes return 503, the old statement survives, and a same-ID retry reconciles exactly once (17 checks over 14 requests, [details](docs/REQUEST_RECOVERY.md)).
- **Reconciled against Stripe's invoice engine.** 50 accounts and 73 statement revisions billed in a Stripe sandbox as invoices and native Stripe invoice revisions: **40 match to the cent, 10 differ by exactly 1 cent, 0 unexplained**, and both sides total 910,181 cents. Each 1-cent gap is Stripe rounding every line while Meterwork rounds the statement once; an offline verifier recomputes every cent ([Stripe](docs/STRIPE.md)).
- **Fuzzed against its own API document.** [Schemathesis](https://github.com/schemathesis/schemathesis) generated valid and invalid requests for every operation against PostgreSQL. The first run failed on 11 of the 19 operations it had then: wrong methods answered 404 instead of 405, undocumented 404s, error bodies that broke the documented schema, rules the schema did not state, and a webhook URL that leaked a raw Python parser error. All fixed and pinned by 9 regression tests; now **0 failures at 300 examples per operation across all 20**, rerun in CI on every push ([findings](docs/API_FUZZ.md)).
- **Tested against a reference model.** Hypothesis runs random sequences of events, batches, corrections, retries, price changes and statement publishes against PostgreSQL. After every step the ledger, duplicate counter and every published statement must match a separate 60-line model of the rules. It caught **9 of 9 seeded billing bugs** and shrinks each failure to the shortest failing sequence ([model tests](docs/MODEL_TESTS.md)).
- 353 Python tests and 27 runtime acceptance checks ([runtime security](docs/RUNTIME_SECURITY.md)).
- **Deployed on free tiers.** A smoke test against the live URL passes **23 of 23 checks**, including retry deduplication, a 409 on conflicting event reuse, a correction that keeps both statement revisions, tenant isolation, signed webhooks for both revisions, and a batch that is stored whole or not at all and charged once when retried ([1 January 2027](docs/live/smoke-2027-01-01.json)). A scheduled GitHub Actions job reruns it against the live URL every day ([deploy](docs/DEPLOY.md)).

```mermaid
flowchart LR
  UI[Browser console + event SDK] --> API[FastAPI sandbox]
  API --> RLS[Token-derived PostgreSQL RLS]
  RLS --> LEDGER[Append-only usage events]
  LEDGER --> RATE[Effective-dated integer rating]
  RATE --> STMT[Immutable statement revisions]
  STMT --> UI
  STMT --> OUTBOX[Webhook outbox, same transaction]
  OUTBOX --> DISPATCH[Dispatcher, two-function login]
  DISPATCH --> HOOK[Your HTTPS endpoint]
```

**Data model:** grain, keys, history strategy and consumers for every table are in [docs/DATA_MODEL.md](docs/DATA_MODEL.md).

## Run it

Python 3.12+ and Docker Compose v2. Local only, no cloud account.

```sh
python -m starter.local doctor   # check prerequisites
python -m starter.local setup    # create local credentials
python -m starter.local up       # start PostgreSQL + API
python -m starter.client         # send, replay and correct an event, export the statement
```

## Decisions

1. **The database commit is the acknowledgement; no message broker.** The workload fits one transactional database, and a broker would add a second place where an event can be lost or duplicated. Webhooks follow the same rule: the outbox row commits with the statement, and `FOR UPDATE SKIP LOCKED` leases let several dispatchers share the work.
2. **Two clocks, immutable revisions.** Prices carry a business-effective date and a recorded time, so a backdated price creates a new statement revision instead of rewriting the old one.
3. **Tenant isolation in the database.** Row-level security is driven by the bearer token, and the API runs as a restricted role, so a forged tenant ID in a request cannot read another account.

## Limits

- Synthetic data and seeded activity. Statements are estimates; no payments are collected. No real customers. The Stripe check ran in test mode in a no-account sandbox, so it used invoice quantities, not Billing Meters ([limits](docs/STRIPE.md#limits)).
- The live API runs on free tiers (Render Free + Neon Free, Frankfurt) with synthetic sandbox data. It sleeps when idle and is not a load-test target. The GitHub Pages site is a read-only snapshot.
- Capacity and batch throughput are measured on one machine over loopback, not in the cloud. Load shedding protects latency past the ceiling; it does not add capacity.
- AI-assisted build and review.

More: [full evidence, verify commands and threat checks](docs/DETAILS.md) · [what changes at 100x](docs/SCALING.md) · [contract](docs/CONTRACT.md) · [CI](https://github.com/VasilenData/usage-metering-platform/actions)

**Stack:** Python 3.12, FastAPI, PostgreSQL 17 and 18, psycopg_pool, pytest, Hypothesis, Schemathesis, Standard Webhooks, Docker Compose, GitHub Actions, Render, Neon, Stripe Billing (test mode).
