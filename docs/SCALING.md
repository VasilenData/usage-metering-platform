# What changes at 100x

A design note, not a measurement. The measured ceiling today is 320 requests per second on two workers, up from 120 after connection reuse ([capacity](CAPACITY.md)). Since 1 January 2027 a client can send up to 100 events per request: one local worker then carried 3,368 events per second instead of 246 ([batch](BATCH.md)). The workers are now CPU-bound. Load shedding is in place (a per-worker cap on requests in progress keeps p95 near 44 ms at 480 requests per second), so the next step is more workers before any of the changes below.

| Part | Today | Likely limit at 100x | Change |
|---|---|---|---|
| Ingestion | One durable PostgreSQL commit per request is the acknowledgement: one event, or a batch of up to 100 that is stored whole or not at all ([batch](BATCH.md)) | Write rate and WAL volume on one primary | Multi-row inserts inside a batch next (each event is still its own `INSERT`). If that is not enough, put a log (Kafka or Redpanda) in front. The composite event identity already rejects duplicates, so an at-least-once consumer keeps the same exactly-once billing result |
| Admission and quotas | Shared admission rows in PostgreSQL, exact | Hot rows: every request for an account updates the same row | Token buckets in Redis per account, reconciled to PostgreSQL. Trade-off: quotas become approximate for a few seconds |
| Usage table | One append-only table | Index growth and vacuum on a hot table | Partition by month; old partitions become read-only |
| Rating and statements | Computed on demand | Repeated rating of the same history | Rate once per closed period and store it; only late events trigger a new revision, which the revision model already supports |
| Database connections | Pooled per worker (`METER_DB_POOL_SIZE`) | Server connection limit as workers multiply | Put PgBouncer in transaction mode in front; request state is already transaction-local |
| Tenant isolation | RLS on every query | Small per-query cost; fine | Keep. Add the tenant ID as the leading column of hot indexes |

What stays the same: immutable revisions, the two clocks, and the rule that a retry with the same ID is charged once. Those are the guarantees the scaling changes have to keep, and the existing verify scripts are how I would check they still hold.
