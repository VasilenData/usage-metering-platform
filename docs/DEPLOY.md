# Deploy on free tiers

**Live:** https://meterwork.onrender.com

| Part | Service | Plan | Region |
|---|---|---|---|
| API + site | Render web service, this repo's `Dockerfile` | Free | Frankfurt |
| Database | Neon PostgreSQL 18 | Free | Frankfurt (AWS eu-central-1) |

Cost: €0. No payment card is on either account. Synthetic sandbox data only: no customers and no money collected.

## Proof

Smoke test on 2026-12-13 against the live URL: **15 of 15 checks pass** ([smoke-2026-12-13.json](live/smoke-2026-12-13.json)).

Redeployed on 2026-12-28 at commit be8b71b, which adds the `/internal/admission` counters (in-flight limit, in flight, shed). The smoke test after that deploy: **15 of 15** ([smoke-2026-12-28.json](live/smoke-2026-12-28.json)).

Redeployed on 2026-12-29 at commit 7decae2, which adds [signed webhooks](WEBHOOKS.md). The smoke test now also registers the built-in test inbox and waits for both statement events: **21 of 21** ([smoke-2026-12-29.json](live/smoke-2026-12-29.json)). Both events arrived signed and the revised event's change matched the two amounts.

Redeployed on 2026-12-30 at commit 1b344df, which applies the [API fuzzing fixes](API_FUZZ.md): a wrong method on an API route now answers 405 with the route's methods in `Allow`, and the OpenAPI document states every error the API returns. Smoke test: **21 of 21** ([smoke-2026-12-30.json](live/smoke-2026-12-30.json)); `GET /api/sandbox` on the live URL returns `405` with `Allow: POST`.

Redeployed on 2027-01-01 at commit e7d9d11, which adds [batch ingestion](BATCH.md). The smoke test now also stores a 3-event batch that includes a correction, sends a 2-event batch whose second event is invalid (a 422 naming `events[1]`, and neither event stored), and retries the first batch (3 duplicates, total units unchanged at 55): **23 of 23** ([smoke-2027-01-01.json](live/smoke-2027-01-01.json)).

It checks health, the served site, security headers, the public demo, 401 without a token, sandbox creation, ingest, an exact retry accepted and counted once, 409 on a conflicting reuse of the same event ID, statement publish, a correction, the republish keeping both revisions, and tenant isolation. Since 2026-12-29 it also checks that the webhook dispatcher is on, that a cloud-metadata URL is refused, and that `statement.published` and `statement.revised` reach the test inbox with valid signatures.

**Checked daily.** [live-smoke.yml](../.github/workflows/live-smoke.yml) reruns the same test from GitHub Actions every day at 05:41 UTC (GitHub may start it late) and fails the run if any check fails. First run, 2026-12-28: 15 of 15 ([run](https://github.com/VasilenData/usage-metering-platform/actions/runs/52248675604)). Each run creates one disposable sandbox that expires after an hour, so the daily check does not grow the database.

Run it yourself (it refuses to overwrite an existing file):

```sh
python verify_live.py --base-url https://meterwork.onrender.com --output docs/live/smoke-<date>.json
```

The timings in that file come from one remote client and include network time. They are not a server benchmark. Capacity numbers in [CAPACITY.md](CAPACITY.md) come from local runs.

## How it was set up

1. **Neon.** Create a project (Postgres only). Run the bootstrap with the owner's direct (non-pooled) URL:

   ```sh
   ADMIN_DATABASE_URL="<owner URL>&options=-c%20createrole_self_grant%3Dset" \
   METER_RUNTIME_PASSWORD="<generated>" python bootstrap_runtime.py
   ```

   Neon's owner role is not a superuser. Without `createrole_self_grant=set` the bootstrap stops at `must be able to SET ROLE "meter_control"`, because `ALTER ... OWNER TO meter_control` needs that grant.

2. **Render.** New Web Service from the public repo, Docker runtime, Free plan, health check path `/healthz`. Environment variables (values stay in Render):
   - `METER_RUNTIME_DATABASE_URL`: the restricted `meter_api_runtime` role, `sslmode=require`
   - `METER_DB_POOL_SIZE=3`
   - `METER_MAX_IN_FLIGHT=8`
   - `METER_DISPATCH_DATABASE_URL`: the `meter_dispatch` login, `sslmode=require` (starts the webhook dispatcher; leave it unset to run without webhooks)
   - `METER_PUBLIC_URL=https://meterwork.onrender.com` (the address the built-in test inbox is reached at)

   The service was created from the public repo URL, so Render does not redeploy on push. After a code change, use Manual Deploy > Deploy latest commit, then rerun the smoke test.

## Upgrading the running deployment

The 2026-12-29 webhook release changed the database, so the order mattered. The running code checks the exact list of database functions when it starts, so old code refuses a new database and new code refuses an old one.

1. Record row counts, then run the access-only upgrade against Neon with the owner URL, the existing runtime password and a new `METER_DISPATCH_PASSWORD`:

   ```sh
   python -c "from bootstrap_runtime import configure_runtime; configure_runtime(ADMIN_URL, RUNTIME_PASSWORD, DISPATCH_PASSWORD)"
   ```

   It adds the webhook tables and functions in one transaction and does not seed or rewrite data. Row counts before and after were identical (7 accounts, 11 usage events, 8 statements).
2. Add the two new variables in Render with **Save only**, then Manual Deploy > Deploy latest commit. Render took under a minute.
3. Rerun the smoke test.

**A bug this caught before it reached Neon.** The upgrade was rehearsed first on a local PostgreSQL 18.7 (Neon's version) with an owner role copied from Neon's attributes: not a superuser, `CREATEROLE`, `BYPASSRLS`, and allowed to `SET ROLE meter_control` without inheriting its rights. The first upgrade there failed with `must be owner of table admission_windows`. Every test had bootstrapped as a superuser, so none had seen it, and the earlier code had the same flaw. `configure_runtime` now inherits `meter_control` for its own transaction only and restores the owner's grant exactly before commit. [tests/test_managed_owner.py](../tests/test_managed_owner.py) reproduces Neon's owner model and fails without the fix.

## Reading the load-shedding counters

`GET /internal/admission` returns the in-flight cap and two counters for the worker process that answers:

```json
{"limit": 8, "in_flight": 0, "shed": 0}
```

- `limit` is `METER_MAX_IN_FLIGHT` (0 turns shedding off).
- `in_flight` is how many `/api/` requests that worker is serving right now. The request to this endpoint is not counted.
- `shed` is how many `/api/` requests that worker answered with 503 because it was at the limit, since it started.

The numbers are per worker, not per service. With more than one worker, repeated calls may be answered by different workers and return different counters. The counters reset when the process restarts, and the free tier restarts it after sleep. The path is outside `/api/`, so it is never shed itself. It needs no token. Check it with `curl https://meterwork.onrender.com/internal/admission`. It was deployed to Render on 2026-12-28 (see Proof above).

## Limits

- **The service sleeps after 15 minutes idle.** The first request after that can take up to about a minute while it wakes ([Render free tier](https://render.com/docs/free)). Neon's free compute also scales to zero.
- **Free usage caps.** If the monthly free hours or build minutes run out, Render suspends the service or pauses builds until the next month. With no card on file, nothing is charged.
- **Bounded storage.** At most 64 live sandboxes. Each expires after 1 hour and holds at most 500 events ([runtime_schema.sql](../runtime_schema.sql)).
- **Shared anonymous allowance.** Forwarded headers are ignored because no trusted proxy is configured. Anonymous visitors are counted by the proxy address, so a burst can return 429 sooner. This fails safe.
- **Webhooks wait while it sleeps.** The dispatcher runs inside the web service, so queued retries go out only once something wakes it ([WEBHOOKS.md](WEBHOOKS.md#limits)).
- Not a load-test target.

## Undo

Delete the Render service and the Neon project. Nothing else depends on them.
