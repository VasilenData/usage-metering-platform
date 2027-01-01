# Batch ingestion

`POST /api/usage/batch` takes 1 to 100 usage events in one request and one database transaction. Either every event is stored or none is.

```sh
curl -X POST https://meterwork.onrender.com/api/usage/batch \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"events": [
        {"id": "call-1", "source": "api", "occurred_at": "2026-12-31T10:00:00Z", "units": 40},
        {"id": "call-2", "source": "api", "occurred_at": "2026-12-31T10:01:00Z", "units": 25},
        {"id": "refund-1", "source": "api", "occurred_at": "2026-12-31T10:00:00Z", "units": -10, "correction_of": "call-1"}
      ]}'
```

```json
{"events": 3, "accepted": 3, "duplicates": 0, "results": [{"source": "api", "id": "call-1", "accepted": true, "duplicate": false}, ...]}
```

## Rules

- Every event keeps the single-event rules. The same identity and content again is a duplicate; the same identity with different content is a `409`. A correction can refer to an original earlier in the same batch.
- One bad event stores nothing, and the error names it by position: `events[2]: Correction would create negative usage`. Fix it and send the same batch again; the events already in the ledger come back as duplicates, so nothing is charged twice.
- `409`, `422` and `429` all mean nothing in the batch was stored. A `503` with `"outcome": "unknown"` keeps its existing meaning: retry with the same event ids.
- The body limit is 64 KB for this path and 8 KB everywhere else. 100 events with every field at its longest come to about 37 KB, and a test sends exactly that batch.
- A batch is one request against the 120-per-minute account allowance. Every event counts toward the 500-event sandbox cap.
- The browser SDK has `sendUsageBatch(events)`. It fixes the event ids before the first attempt, so its automatic retry is a duplicate, never a second charge.

## Measured

[verify_batch.py](../verify_batch.py), 1 January 2027, [report](batch/2027-01-01.json). One API worker and PostgreSQL 17.12 on one 17-core machine over loopback: PostgreSQL on CPUs 0-1, the worker on 2-3, the load client on 8-11. Connection pool 10. Each batch size ran 3 times, each time in a fresh database with 64 sandbox accounts. 8 client threads sent every request once, then sent them all again.

| Events per request | Events/s (median) | Range over 3 runs | Requests/s | p50 ms | p95 ms | vs one at a time |
|---|---|---|---|---|---|---|
| 1 (single endpoint) | 246 | 243 to 258 | 245.6 | 32.1 | 41.3 | 1.0x |
| 10 | 1,563 | 1,508 to 1,582 | 156.3 | 50.5 | 62.1 | 6.4x |
| 25 | 2,452 | 2,288 to 2,552 | 98.1 | 80.9 | 95.7 | 10.0x |
| 50 | 3,047 | 2,920 to 3,080 | 60.9 | 130.4 | 153.1 | 12.4x |
| 100 | 3,368 | 3,363 to 3,544 | 33.7 | 234.5 | 268.4 | 13.7x |

**Why it is faster.** A single event pays for authentication, the account allowance check and its own commit. PostgreSQL recorded **6.9 commits per event** one at a time and **0.07 per event** in batches of 100.

**The trade-off.** A 100-event request takes longer (p95 268 ms against 41 ms), but that is 2.7 ms per event. Batching suits backfills and clients that buffer usage; interactive calls can keep using `POST /api/usage`.

**Checks: 90 of 90 passed** (6 per run and size):

- every request answered 2xx;
- the first pass accepted every event;
- the second pass stored nothing and counted every event as a duplicate;
- the duplicate counters match the replay;
- an independent SQL query, under the restricted runtime login, found exactly the events and units sent for all 64 accounts;
- no PostgreSQL deadlocks.

The report records SHA-256 hashes of the measured source files.

**A finding along the way.** With the in-flight cap at exactly 8 and 8 closed-loop clients, a trial run turned away 519 of 3,200 single-event requests (16%) with the safe `503` "not accepted". The worker counts a request as in flight until its response has been sent, so a client's next request can arrive first. Shedding was off for the measurement above. On a deployment, set the cap above the number of connections one client will hold open. Reproduce with `METER_MAX_IN_FLIGHT=8 python verify_batch.py --runs 1 --sizes 1`.

## Tests

- [tests/test_batch.py](../tests/test_batch.py), 37 tests:
  - the store rules on both the admin login and the restricted runtime login;
  - atomic rollback on every kind of bad event;
  - corrections inside a batch, and the 500-event cap counted across a batch;
  - tenant isolation, including one account's token trying to write into another;
  - HTTP statuses and the 64 KB and 8 KB limits;
  - a check that the measurement plan stays inside every account limit.
- 8 seeded faults, all caught: per-event commits, a cap count that does not advance, an error without its position, an error with the wrong type, one duplicate counted per batch, duplicates not counted, no size bound, and 64 KB applied to every path.
- [Schemathesis](API_FUZZ.md) fuzzes the new operation with the other 19 on every push.
- The [model-based test](MODEL_TESTS.md) mixes batches with single events, corrections, retries and price changes.

## Limits

- Local measurement on one machine, not the hosted free tier.
- Inside the transaction, each event is still its own `INSERT`. A multi-row insert is the next step if the batch path needs to go faster.

## Reproduce

```sh
export TEST_DATABASE_URL=postgresql://...:5432/anything_test   # a disposable database
taskset -c 8-11 python verify_batch.py --runs 3 --worker-cpus 2,3 --output local-evidence/batch.json
```
