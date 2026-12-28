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

It checks health, the served site, security headers, the public demo, 401 without a token, sandbox creation, ingest, an exact retry accepted and counted once, 409 on a conflicting reuse of the same event ID, statement publish, a correction, the republish keeping both revisions, and tenant isolation.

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

   The service was created from the public repo URL, so Render does not redeploy on push. After a code change, use Manual Deploy > Deploy latest commit, then rerun the smoke test.

## Limits

- **The service sleeps after 15 minutes idle.** The first request after that can take up to about a minute while it wakes ([Render free tier](https://render.com/docs/free)). Neon's free compute also scales to zero.
- **Free usage caps.** If the monthly free hours or build minutes run out, Render suspends the service or pauses builds until the next month. With no card on file, nothing is charged.
- **Bounded storage.** At most 64 live sandboxes. Each expires after 1 hour and holds at most 500 events ([runtime_schema.sql](../runtime_schema.sql)).
- **Shared anonymous allowance.** Forwarded headers are ignored because no trusted proxy is configured. Anonymous visitors are counted by the proxy address, so a burst can return 429 sooner. This fails safe.
- Not a load-test target.

## Undo

Delete the Render service and the Neon project. Nothing else depends on them.
