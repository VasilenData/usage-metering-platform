# HTTP API capacity

**The measured ceiling rose from 120 to 320 requests per second (2.7x) after one change: reusing database connections. Both runs agree, before and after.**

Evidence: [before-pool.json](capacity/before-pool.json) · [pooled.json](capacity/pooled.json) · [diagnosis runs and scripts](capacity/diagnosis/)

**Past the ceiling the API now turns extra requests away instead of queueing them. At 480 requests per second, successful throughput rose from 357 to 448 per second and p95 fell from about 2 s to 44 ms** ([load shedding](#overload-load-shedding)).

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
- **After:** ceiling 320 RPS in both runs. 88 of 90 checks passed; the 2 failures are explained under [Overload](#overload-load-shedding).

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

## Overload: load shedding

**The problem.** At 480 RPS, above the ceiling, throughput collapsed to 162 / 175 RPS with p95 near 6 s. 7 and 3 of 7,200 requests got no response within the client's 15 s timeout. The ledger check requires every usage request to get an answer, so it failed for that step in both runs: those are the 2 failed checks above. Every accepted event was still in the ledger exactly once, and all 18 statement checks matched the oracle. The cause was queueing: every request was accepted, so past the ceiling they waited behind each other.

**The fix.** [overload.py](../overload.py) caps the API requests in progress per worker (`METER_MAX_IN_FLIGHT`; off by default, 8 in `compose.yaml`). Above the cap a worker answers `503` with `Retry-After: 1` and `"outcome": "not_accepted"` at once, before it reads the body, authenticates or runs any SQL. A turned-away request has no side effect, so it is always safe to retry. The load test checks that: a usage event that got this 503 must never appear in the ledger.

**Measured.** Four settings in one session, same CPU pinning, two runs each, 15-second steps. "Successful" means 2xx responses per second; p95 is for those responses.

| Cap per worker | Turned away at 120-320 RPS | 400 RPS: successful, p95 | 480 RPS: successful, p95 | 480 RPS: turned away |
|---|---:|---:|---:|---:|
| off | 0 | 387 / 386, 459 / 402 ms | 367 / 348, 1,909 / 2,648 ms | 0 |
| 4 | 10 of 20,400 | 395 / 396, 17 / 17 ms | 456 / 459, 19 / 19 ms | 4.9% / 4.4% |
| **8 (default)** | **0** | **396 / 399, 34 / 18 ms** | **448 / 448, 43 / 44 ms** | **6.6% / 6.4%** |
| 16 | 0 | 395 / 393, 74 / 84 ms | 432 / 443, 92 / 90 ms | 9.6% / 7.3% |

- At 480 RPS, cap 8 served 448 successful requests a second in both runs, against a mean of 357 without the cap (+25%), and p95 fell from 1.9-2.6 s to 43-44 ms. The 6.4-6.6% it turned away got an answer at once instead of waiting.
- No request went unanswered in any of the 40 steps. All 200 correctness checks passed across the four files, and no turned-away usage event reached the ledger.
- Why 8: it turned nothing away up to 320 RPS and passed the 400 step in both runs. Cap 4 gave the lowest latency but turned away 10 requests at normal load and failed the 400 step once (1.22% 503s against the 1% limit). Cap 16 let latency rise and turned more away at 480.
- Shedding protects latency and accepted work above the ceiling; it does not add capacity. The 480 step still fails the ceiling definition because more than 1% of requests get 503.
- **Variation between sessions.** In this session the API without the cap passed 400 RPS in both runs (p95 459 and 402 ms, just under the 500 ms limit) and held 367 / 348 RPS at 480 with no timeouts, better than the earlier session. The code path was the same apart from the pass-through check and a shared header constant. So the cap is compared only within one session, and the headline ceiling stays at the earlier, lower 320 RPS: both sessions passed it.

Evidence: [cap-off.json](capacity/load-shedding/cap-off.json) · [cap-4.json](capacity/load-shedding/cap-4.json) · [cap-8.json](capacity/load-shedding/cap-8.json) · [cap-16.json](capacity/load-shedding/cap-16.json)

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
# Load shedding: repeat with --max-in-flight 0, 4, 8 and 16
taskset -c 8-11 python verify_capacity.py --runs 2 --step-seconds 15 \
  --rates 120,240,320,400,480 --worker-cpus 2,3 --db-pool-size 10 --max-in-flight 8 --output local-evidence/cap-8.json
```
