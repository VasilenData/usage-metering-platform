-- Signed webhooks (December 2026). Applied by full initialization (Store) and by the access-only bootstrap
-- (configure_runtime), so restoring or upgrading an existing database adds these tables without touching
-- any ledger data. Every statement is idempotent. The outbox row is written in the same transaction as the
-- statement it announces, so a statement is never published without its notification or the reverse.
CREATE TABLE IF NOT EXISTS webhook_endpoints (
    tenant_id text NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    id text NOT NULL UNIQUE CHECK (id ~ '^we_[0-9a-f]{32}$'),
    url text NOT NULL CHECK (url ~ '^https://' AND length(url) <= 512),
    secret text NOT NULL CHECK (secret ~ '^whsec_[A-Za-z0-9+/]{43}=$'),
    inbox boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, id)
);
CREATE TABLE IF NOT EXISTS webhook_outbox (
    tenant_id text NOT NULL,
    event_id text NOT NULL CHECK (event_id ~ '^msg_[0-9a-f]{32}$'),
    endpoint_id text NOT NULL,
    event_type text NOT NULL CHECK (event_type IN ('statement.published','statement.revised','webhook.test')),
    payload jsonb NOT NULL CHECK (octet_length(payload::text) <= 4096),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','delivered','dead')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    attempt_limit integer NOT NULL DEFAULT 8 CHECK (attempt_limit BETWEEN 1 AND 64),
    next_attempt_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    lease_token text, lease_until timestamptz,
    delivered_at timestamptz, last_status integer, last_error text,
    PRIMARY KEY (tenant_id, event_id, endpoint_id),
    FOREIGN KEY (tenant_id, endpoint_id) REFERENCES webhook_endpoints(tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS webhook_due ON webhook_outbox(next_attempt_at) WHERE status = 'pending';
CREATE TABLE IF NOT EXISTS webhook_attempts (
    tenant_id text NOT NULL, event_id text NOT NULL, endpoint_id text NOT NULL,
    attempt integer NOT NULL CHECK (attempt > 0),
    started_at timestamptz NOT NULL, duration_ms integer NOT NULL CHECK (duration_ms >= 0),
    http_status integer, error text,
    outcome text NOT NULL CHECK (outcome IN ('delivered','retry','dead')),
    PRIMARY KEY (tenant_id, event_id, endpoint_id, attempt),
    FOREIGN KEY (tenant_id, event_id, endpoint_id) REFERENCES webhook_outbox ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS webhook_inbox (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id text NOT NULL, endpoint_id text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    webhook_id text, webhook_timestamp text, webhook_signature text,
    body text NOT NULL CHECK (octet_length(body) <= 8192),
    FOREIGN KEY (tenant_id, endpoint_id) REFERENCES webhook_endpoints(tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS webhook_inbox_endpoint ON webhook_inbox(endpoint_id, id);

DO $$
DECLARE relation text;
BEGIN
 FOREACH relation IN ARRAY ARRAY['webhook_endpoints','webhook_outbox','webhook_attempts','webhook_inbox'] LOOP
   EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', relation);
   EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY', relation);
 END LOOP;
END
$$;
