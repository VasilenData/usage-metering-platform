# What changes at 100x

A design note, not a measurement. The measured load today is 350 requests in 30 s across two workers (about 12 per second, p95 199 ms). 100x is roughly 1,200 requests per second. The real ceiling has not been measured, so the first step would be a stepped load test to find where p95 and errors break.

| Part | Today | Likely limit at 100x | Change |
|---|---|---|---|
| Ingestion | One durable PostgreSQL commit per event is the acknowledgement | Write rate and WAL volume on one primary | Batch inserts per request window first. If that is not enough, put a log (Kafka or Redpanda) in front. The composite event identity already rejects duplicates, so an at-least-once consumer keeps the same exactly-once billing result |
| Admission and quotas | Shared admission rows in PostgreSQL, exact | Hot rows: every request for an account updates the same row | Token buckets in Redis per account, reconciled to PostgreSQL. Trade-off: quotas become approximate for a few seconds |
| Usage table | One append-only table | Index growth and vacuum on a hot table | Partition by month; old partitions become read-only |
| Rating and statements | Computed on demand | Repeated rating of the same history | Rate once per closed period and store it; only late events trigger a new revision, which the revision model already supports |
| Tenant isolation | RLS on every query | Small per-query cost; fine | Keep. Add the tenant ID as the leading column of hot indexes |

What stays the same: immutable revisions, the two clocks, and the rule that a retry with the same ID is charged once. Those are the guarantees the scaling changes have to keep, and the existing verify scripts are how I would check they still hold.
