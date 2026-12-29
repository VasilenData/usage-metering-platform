# Data model

**One question drives the model: when a charge changes, which event or price changed it, and what did the system know at the time?** Meterwork stores usage as tenant-scoped events, rates those events against effective-dated prices, and keeps each published statement revision. The statement document carries its event lines and price references so a later revision can be reconciled.

Example from the evidence: a late correction keeps the previous statement revision and breaks the change down to a **-150-cent invoice change** and a **+1,500 microUSD rounding residual** ([finance bridge](FINANCE_BRIDGE.md)). Under load, every accepted usage event must appear exactly once in the ledger and every statement must match an independent SQL oracle ([capacity](CAPACITY.md)).

```mermaid
erDiagram
  tenants ||--o{ usage_events : "tenant_id"
  tenants ||--o{ prices : "tenant_id"
  tenants ||--o{ statements : "tenant_id"
  tenants ||--o{ product_events : "tenant_id"
  usage_events ||--o{ usage_events : "tenant_id + source + correction_of"
```

Statement lines refer to event and price identities inside `document` JSONB. The schema does not declare foreign keys from statements to those source rows. `meter_api.admission_windows` is private request-admission state, not billing history.

## The key idea: revisions preserve what was known

Usage is keyed by tenant, source, and event ID. Corrections append signed deltas instead of changing an original event. Prices have an effective time for rating and a recorded time for what the system knew. A statement is a deterministic estimate from a tenant snapshot at `known_at`; a later correction or backdated price creates a new revision rather than overwriting the prior document ([billing.py](../billing.py), [CONTRACT](CONTRACT.md)).

## Tables

| Model/Table | Grain: one row per | Key (tested or enforced, and how) | Materialized/stored as |
|---|---|---|---|
| `tenants` | Account or sandbox | `id` primary key; `token_hash` unique; `scope` is constrained | PostgreSQL table, [schema](../schema.sql) |
| `usage_events` | Usage event or signed correction | `(tenant_id, source, id)` primary key; tenant FK; correction FK to `(tenant_id, source, id)`; `units` cannot be zero | Append-shaped PostgreSQL ledger; [schema](../schema.sql) |
| `prices` | Tenant price version at an effective boundary | `(tenant_id, id)` primary key; `(tenant_id, effective_from)` unique; nonnegative integer price | PostgreSQL table with `effective_from` and `recorded_at`; [schema](../schema.sql) |
| `statements` | Tenant statement revision for a billing month | `(tenant_id, id)` primary key; `(tenant_id, month, revision)` unique; `(tenant_id, month, content_sha256)` unique; revision must be positive | PostgreSQL table; full JSONB statement document and content hash; [schema](../schema.sql) |
| `product_events` | Tenant event ID | `(tenant_id, event_id)` primary key | PostgreSQL event table; JSONB properties; [schema](../schema.sql) |
| `meter_api.admission_windows` | Active account or anonymous-peer request window | `(kind, identity_hash)` primary key; `kind` constrained; `hits` length constrained | Private PostgreSQL state, accessed by a fixed function; [runtime schema](../runtime_schema.sql) |
| `webhook_endpoints` | Registered receiver for an account | `(tenant_id, id)` primary key; `id` unique and pattern-checked; `https://` URL of at most 512 characters; `whsec_` secret pattern; tenant FK with cascade | PostgreSQL table under forced RLS; [webhook schema](../webhook_schema.sql) |
| `webhook_outbox` | Event for one endpoint (a message fans out to each endpoint) | `(tenant_id, event_id, endpoint_id)` primary key; endpoint FK with cascade; status, attempt and payload-size checks | Transactional outbox written in the statement's transaction; partial index on due rows; [webhook schema](../webhook_schema.sql), [WEBHOOKS](WEBHOOKS.md) |
| `webhook_attempts` | Delivery attempt | `(tenant_id, event_id, endpoint_id, attempt)` primary key; outbox FK with cascade; outcome constrained | Append-only attempt log written by a fixed function; [webhook schema](../webhook_schema.sql) |
| `webhook_inbox` | Request received by the built-in test inbox | Identity primary key; endpoint FK with cascade; body at most 8 KB; last 50 kept per endpoint | PostgreSQL table under forced RLS; [webhook schema](../webhook_schema.sql) |

The ordinary indexes are `usage_month(tenant_id, occurred_at)` and `product_time(tenant_id, occurred_at)`. No separate unique indexes or `UPDATE`/`DELETE`-blocking triggers are declared in the reviewed schema files.

## Correctness checks

- The capacity check requires each accepted usage event exactly once in the ledger and each account statement to match an independent SQL oracle ([CAPACITY](CAPACITY.md)).
- Usage identity and payload hashes make exact retries duplicates and changed-content reuse a conflict; primary keys also prevent a second row for the same identity ([store.py](../store.py), [runtime_store.py](../runtime_store.py)).
- The rating function validates tenant ownership, event identity, correction bounds, price coverage, and integer line and total amounts ([billing.py](../billing.py)).
- The revision diff checks statement fingerprints, line arithmetic, totals, prior-event retention, and conservation of the reported change ([statement_diff.py](../statement_diff.py)).
- The finance exporter independently rerates each selected statement from scoped source rows at its knowledge cutoff and checks the declared revision set ([finance_export.py](../finance_export.py), [FINANCE_BRIDGE](FINANCE_BRIDGE.md)).

## How history is kept

`usage_events` records `occurred_at` and database-assigned `received_at`. The API acknowledges an accepted insert after the transaction commits. A retry with the same tenant, source, ID, and payload hash does not insert or charge another usage line. Reusing that identity with changed content fails. A correction must reference an existing original in the same tenant and source, keep its occurrence time, and cannot reduce the original's cumulative units below zero ([CONTRACT](CONTRACT.md), [REQUEST_RECOVERY](REQUEST_RECOVERY.md)).

Prices are selected by `effective_from <= event occurred_at`, not by arrival time. `recorded_at` records when a price entered the database; statements use `known_at` to bound both source-event receipt and price receipt. Backdated prices can affect a new statement revision without changing the prior revision's historical calculation ([billing.py](../billing.py), [CONTRACT](CONTRACT.md)).

`billing.rate` creates one line per included event and fingerprints source and content. `Store.publish` returns the existing document when the month and content hash already exist; otherwise it assigns the next revision. `statement_diff.compare_statements` computes, but does not persist, a forward bridge: new originals are `late_usage`, new corrections are `usage_correction`, and repricing of an existing event is `price_change`. It rejects removed or altered prior source lines and requires the bridge to sum to the published total change ([store.py](../store.py), [statement_diff.py](../statement_diff.py)).

Amounts remain integer microUSD through rating. Finance selects the latest statement revision for a current invoice and retains earlier revisions as history; the demonstration invoice policy rounds once, half-up, at the final statement total and keeps the residual explicit ([finance_export.py](../finance_export.py), [FINANCE_BRIDGE](FINANCE_BRIDGE.md)). These are estimates, not collected payments.

The database files do not define triggers that block `UPDATE` or `DELETE`. The restricted HTTP role receives read/insert access to ledger and statement tables, read-only access to prices, and no update/delete grants; the control role has separate administrative permissions. Append-only behavior is therefore an HTTP/runtime permission boundary, not an immutable-table trigger ([runtime schema](../runtime_schema.sql), [RUNTIME_SECURITY](RUNTIME_SECURITY.md)).

## How tenants are isolated

The HTTP runtime derives tenant identity from the bearer token digest through fixed `meter_api` functions. It sets the token transaction-locally; row-level security scopes usage, prices, statements, and product events to the derived tenant. Public demo reads use a separate explicit scope. The runtime login cannot read the tenant token table or write prices, and startup checks require forced row security and the dedicated restricted role ([runtime_store.py](../runtime_store.py), [runtime schema](../runtime_schema.sql), [RUNTIME_SECURITY](RUNTIME_SECURITY.md)).

`store.py` also contains an offline fixture/control path with a separate legacy role and `app.tenant_id` selector. That is not the HTTP runtime security boundary; the runtime implementation and security document distinguish the token-derived HTTP path from the legacy fixture interface ([store.py](../store.py), [RUNTIME_SECURITY](RUNTIME_SECURITY.md)).

## Consumers

| Consumer | Reads | Used for |
|---|---|---|
| HTTP API | Tenant-scoped usage, prices, statements, and product events | Ingest usage and analytics events, assign experiment variants, publish and list statements, return account overview ([routes](../app.py)) |
| Web UI | HTTP API for interactive sandbox use; exported `web/demo.json` for the public snapshot | Send or inspect demo activity; the hosted Pages view is read-only ([PRODUCT_ANALYTICS](PRODUCT_ANALYTICS.md), [DETAILS](DETAILS.md)) |
| Finance export | Scoped event and price history plus statement documents | Validate and publish a versioned finance bundle with account mapping, statements, source snapshots, and a manifest ([finance_export.py](../finance_export.py), [FINANCE_BRIDGE](FINANCE_BRIDGE.md)) |
| Product analytics | Tenant-scoped `product_events` passed to pure `analytics.build_report` | Calculate sessions, ordered funnel, day-one retention, and fixed-horizon experiment metrics ([analytics.py](../analytics.py), [PRODUCT_ANALYTICS](PRODUCT_ANALYTICS.md)) |
| Webhook dispatcher | Due `webhook_outbox` rows with endpoint URL and secret, only through `claim_deliveries` and `finish_delivery` as the `meter_dispatch` login | Sign and send `statement.published` and `statement.revised` events, retry with backoff, dead-letter after 8 attempts ([webhooks.py](../webhooks.py), [WEBHOOKS](WEBHOOKS.md)) |

## Limits

- The seeded account and sandbox activity are synthetic. Statements are non-binding estimates; the project does not collect payments or produce legal invoices ([README](../README.md), [CONTRACT](CONTRACT.md)).
- The finance bundle covers selected account/month statement history and each account's own cutoff. Its manifest cutoff is not a cross-account consistent-transaction guarantee ([FINANCE_BRIDGE](FINANCE_BRIDGE.md)).
- The project does not establish production high availability or an operating SLO. Capacity evidence is a bounded local, loopback measurement ([CAPACITY](CAPACITY.md), [CONTRACT](CONTRACT.md)).
- No SQL trigger makes billing rows physically immutable. Administrative/control access remains distinct from the restricted HTTP permissions ([runtime schema](../runtime_schema.sql)).
