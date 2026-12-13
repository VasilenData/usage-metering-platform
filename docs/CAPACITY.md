# HTTP API capacity

**The measured ceiling rose from 120 to 320 requests per second (2.7x) after one change: reusing database connections. Both runs agree, before and after.**

Evidence: [before-pool.json](capacity/before-pool.json) · [pooled.json](capacity/pooled.json) · [diagnosis runs and scripts](capacity/diagnosis/)

## Method

- Two Uvicorn API workers. Open-loop load: requests go out on a fixed schedule whether or not earlier ones finished, so a slow server cannot slow the client down.
- Mix: 70% `POST /api/usage`, 20% `GET /api/statements`, 10% `POST /api/statements`. 64 synthetic accounts in a fresh database for every 15-second step.
- Ceiling = the highest step with completed throughput at least 95% of target, under 1% non-2xx, and p95 under 500 ms.
- After every step, every accepted usage event must appear exactly once in the ledger, and every account's statement must match an independent SQL oracle.
- Same CPU pinning for both versions: PostgreSQL 17 on CPUs 0-1, both API workers on 2-3, load client on 8-11. Two runs each.

## Before and after

Run 1 / run 2. Completed RPS rounded to whole numbers.

| Target RPS | Before: completed | Before: p95 ms | After: completed | After: p95 ms |
|---:|---:|---:|---:|---:|
| 80 | 80 / 80 | 48 / 48 | 80 / 80 | 14 / 13 |
| 120 | 120 / 120 | 59 / 61 | 120 / 120 | 8 / 15 |
| 160 | 121 / 120, fail | 4,235 / 4,133 | 160 / 160 | 14 / 12 |
| 240 | 130 / 125, fail | 3,847 / 3,924 | 240 / 240 | 17 / 15 |
| 320 | not run | | 320 / 320 | 18 / 13 |
| 400 | not run | | 340 / 348, fail | 1,893 / 1,774 |
| 480 | not run | | 162 / 175, fail | 6,021 / 5,728 |

- **Before:** ceiling 120 RPS in both runs. All 60 correctness checks passed.
- **After:** ceiling 320 RPS in both runs. 88 of 90 checks passed; the 2 failures are explained under [Overload](#overload-and-the-2-failed-checks).

## Finding the cause

Without the pool, throughput stalled near 120 RPS. I changed one resource at a time:

| Change, no pool | Ceiling | Completed at 160 RPS |
|---|---:|---:|
| Baseline | 120 | 121 |
| PostgreSQL on 4 cores instead of 2 | 120 | 147 |
| API workers on 4 cores instead of 2 | 120 | 139 |
| `synchronous_commit = off` (no wait for disk flush) | 120 | 143 |

None of them moved the ceiling, so it was not database CPU, worker CPU or commit latency. The workers used 82% of one core at 120 RPS, out of 200% available.

That left connection setup. The runtime opened a new PostgreSQL connection for every database call: authenticate, admit, then the tenant-scoped work.

- With `log_connections` on, one 80 RPS step of 1,200 requests opened **3,861 new API connections, about 3.2 per request** ([counts](capacity/diagnosis/connections-per-step.json)).
- This server accepted about **510 new connections per second** however many threads asked (182 with 1 thread, 510 with 8, 510 with 32). Eight reused connections ran about **11,000 queries per second** ([connection_rate.py](capacity/diagnosis/connection_rate.py)).
- 510 / 3.2 is about 160 requests per second, the point where throughput stalled.

## The fix

`METER_DB_POOL_SIZE` gives each API worker a `psycopg_pool` connection pool. The default is 0 (off), so tests and offline tools keep one connection per call; Compose sets 10.

Why reuse is safe here, each backed by a test in `tests/test_runtime_pool.py`:

- All request state is transaction-local (`SET LOCAL`, `set_config(..., true)`, transaction advisory locks). The next borrower of the same session sees no tenant, no locks and the same 5 s statement budget. Changing the bearer setting to session-level makes this test fail.
- A failed transaction is rolled back before the connection is reused.
- A full pool raises `PoolTimeout`, a subclass of `OperationalError`, so admission still fails closed with 503.
- Each connection is checked before use, so a restarted database is reconnected.

The same 80 RPS step now opens **71 new API connections instead of 3,861**. The full suite (225 tests), the 32 multi-worker checks and the 17 request-recovery checks pass with the pool on.

## The new limit

At 400 RPS the two workers used 194% of their 2 cores ([CPU samples](capacity/diagnosis/cpu-samples.json)). The limit is now Python request handling, not the database. Worker CPU per request fell by about 43%: 0.68% of a core per RPS at 120 RPS before, 0.39% at 320 RPS after.

## Overload and the 2 failed checks

At 480 RPS, above the ceiling, throughput collapsed to 162 / 175 RPS with p95 near 6 s. 7 and 3 of 7,200 requests got no response within the client's 15 s timeout. The ledger check also requires every usage request to return 200, so it failed for that step in both runs. Every account's accepted events were still in the ledger exactly once, and all 18 statement checks matched the oracle.

The API does not shed load yet: overload queues requests instead of rejecting them quickly. The next step is a bound on in-flight requests that returns 503 with `Retry-After`.

## Limits

- One machine, loopback network, synthetic data, gVisor sandbox kernel. These numbers compare two versions on one setup; they are not a production capacity claim.
- 15-second steps, two runs per version. 64 accounts at 120 requests a minute cap the harness at 512 RPS for 15-second steps.
- Measured on the working tree before commit, so `source_commit` in the JSON is the parent commit.
- AI-assisted build and review.

## Reproduce

Use a disposable PostgreSQL 17 cluster and a database whose name ends in `_test`.

```sh
export TEST_DATABASE_URL=postgresql://postgres:<password>@127.0.0.1:<port>/meterline_test
# Start PostgreSQL pinned to CPUs 0-1, for example: taskset -c 0-1 pg_ctl -D <datadir> start
taskset -c 8-11 python verify_capacity.py --runs 2 --step-seconds 15 \
  --rates 20,40,80,120,160,240 --worker-cpus 2,3 --db-pool-size 0 --output local-evidence/before.json
taskset -c 8-11 python verify_capacity.py --runs 2 --step-seconds 15 \
  --rates 20,40,80,120,160,240,320,400,480 --worker-cpus 2,3 --db-pool-size 10 --output local-evidence/pooled.json
```
