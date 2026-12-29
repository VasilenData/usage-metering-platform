-- Run only by the explicit bootstrap command, never by the HTTP application.
CREATE SCHEMA IF NOT EXISTS meter_api;
REVOKE ALL ON SCHEMA meter_api FROM PUBLIC;
GRANT USAGE ON SCHEMA meter_api TO meter_api_runtime, meter_control;
GRANT CREATE ON SCHEMA meter_api TO meter_control;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON public.tenants, public.usage_events, public.prices, public.statements, public.product_events FROM PUBLIC;
REVOKE ALL ON public.webhook_endpoints, public.webhook_outbox, public.webhook_attempts, public.webhook_inbox FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM meter_api_runtime;
GRANT USAGE ON SCHEMA public TO meter_api_runtime, meter_control;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.tenants TO meter_control;
GRANT INSERT ON public.prices TO meter_control;
-- Cascaded retention cleanup also needs the referring rows; the NOLOGIN owner
-- is available only through the fixed, bounded provisioning function below.
GRANT SELECT, DELETE ON public.usage_events, public.product_events, public.statements, public.prices TO meter_control;

-- Additive migration: no ledger rewrite and no allowance reset on reprovision.
-- The runtime cannot read or mutate this private state directly.
CREATE TABLE IF NOT EXISTS meter_api.admission_windows (
 kind text NOT NULL CHECK (kind IN ('account','anonymous')),
 identity_hash text NOT NULL CHECK (identity_hash ~ '^[0-9a-f]{64}$'),
 hits timestamptz[] NOT NULL CHECK (cardinality(hits) BETWEEN 1 AND 240),
 last_seen timestamptz NOT NULL,
 PRIMARY KEY(kind, identity_hash)
);
ALTER TABLE meter_api.admission_windows OWNER TO meter_control;
REVOKE ALL ON meter_api.admission_windows FROM PUBLIC, meter_api_runtime;

CREATE OR REPLACE FUNCTION meter_api.admit_request(bearer text, peer text) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog
AS $$
DECLARE account_id text; bucket_kind text; bucket_key text; allowance integer;
        moment timestamptz; recent timestamptz[];
BEGIN
 IF peer IS NULL OR length(peer) NOT BETWEEN 1 AND 128 THEN
   RAISE EXCEPTION 'Invalid peer identifier' USING ERRCODE='22023';
 END IF;
 SELECT t.id INTO account_id FROM public.tenants t
 WHERE length(bearer) BETWEEN 1 AND 256
   AND t.token_hash=encode(sha256(convert_to(bearer,'UTF8')),'hex')
   AND t.scope='disposable-sandbox' AND t.expires_at > clock_timestamp();
 bucket_kind := CASE WHEN account_id IS NULL THEN 'anonymous' ELSE 'account' END;
 bucket_key := encode(sha256(convert_to(coalesce(account_id,peer),'UTF8')),'hex');
 allowance := CASE WHEN account_id IS NULL THEN 240 ELSE 120 END;
 -- Bounded, short per-kind critical section. A noisy peer cannot hold the
 -- account-kind lock. This deliberately trades throughput for simple fairness.
 PERFORM pg_advisory_xact_lock(87326004, CASE WHEN account_id IS NULL THEN 0 ELSE 1 END);
 moment := clock_timestamp(); -- after waiting: no stale start-of-transaction clock
 DELETE FROM meter_api.admission_windows w
 WHERE w.kind=bucket_kind AND w.last_seen <= moment-interval '60 seconds';
 SELECT ARRAY(SELECT h FROM unnest(w.hits) h WHERE h > moment-interval '60 seconds')
 INTO recent FROM meter_api.admission_windows w
 WHERE w.kind=bucket_kind AND w.identity_hash=bucket_key;
 IF recent IS NULL THEN
   IF (SELECT count(*) FROM meter_api.admission_windows w WHERE w.kind=bucket_kind) >= 256 THEN
     RETURN false; -- never evict an active identity to make room
   END IF;
   INSERT INTO meter_api.admission_windows VALUES(bucket_kind,bucket_key,ARRAY[moment],moment);
   RETURN true;
 END IF;
 IF cardinality(recent) >= allowance THEN RETURN false; END IF;
 UPDATE meter_api.admission_windows w SET hits=array_append(recent,moment),last_seen=moment
 WHERE w.kind=bucket_kind AND w.identity_hash=bucket_key;
 RETURN true;
END
$$;

CREATE OR REPLACE FUNCTION meter_api.current_tenant() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog
AS $$
 SELECT id FROM public.tenants
 WHERE token_hash = encode(sha256(convert_to(current_setting('app.bearer_token', true), 'UTF8')), 'hex')
   AND scope = 'disposable-sandbox' AND expires_at > statement_timestamp()
$$;

CREATE OR REPLACE FUNCTION meter_api.authenticate(bearer text)
RETURNS TABLE(id text, name text, scope text, expires_at timestamptz, duplicate_events bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog
AS $$
 SELECT id,name,scope,expires_at,duplicate_events FROM public.tenants
 WHERE length(bearer) BETWEEN 1 AND 256
   AND token_hash=encode(sha256(convert_to(bearer,'UTF8')),'hex')
   AND scope='disposable-sandbox' AND expires_at > statement_timestamp()
$$;

CREATE OR REPLACE FUNCTION meter_api.demo_metadata()
RETURNS TABLE(id text, name text, scope text, expires_at timestamptz, duplicate_events bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog
AS $$
 SELECT id,name,scope,expires_at,duplicate_events FROM public.tenants
 WHERE id='demo' AND scope='synthetic-demo' AND seed_complete
$$;

CREATE OR REPLACE FUNCTION meter_api.create_sandbox(new_token_hash text)
RETURNS TABLE(id text, name text, scope text, expires_at timestamptz, duplicate_events bigint)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog
AS $$
DECLARE new_id text := gen_random_uuid()::text;
BEGIN
 IF new_token_hash !~ '^[0-9a-f]{64}$' OR new_token_hash IS NULL THEN
   RAISE EXCEPTION 'Invalid sandbox token digest' USING ERRCODE='22023';
 END IF;
 PERFORM pg_advisory_xact_lock(87326002);
 DELETE FROM public.tenants t WHERE t.scope='disposable-sandbox' AND t.expires_at < clock_timestamp();
 IF (SELECT count(*) FROM public.tenants t WHERE t.scope='disposable-sandbox') >= 64 THEN
   RAISE EXCEPTION 'Sandbox capacity reached' USING ERRCODE='P0001';
 END IF;
 INSERT INTO public.tenants(id,name,token_hash,expires_at,scope)
 VALUES(new_id,'Your disposable sandbox',new_token_hash,clock_timestamp()+interval '1 hour','disposable-sandbox');
 INSERT INTO public.prices(tenant_id,id,effective_from,unit_price_microusd)
 VALUES(new_id,'standard-v1','2026-01-01T00:00:00Z',250),
       (new_id,'standard-v2','2026-10-15T00:00:00Z',200);
 RETURN QUERY SELECT t.id,t.name,t.scope,t.expires_at,t.duplicate_events FROM public.tenants t WHERE t.id=new_id;
END
$$;

CREATE OR REPLACE FUNCTION meter_api.count_duplicate() RETURNS void
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = pg_catalog
AS $$
 UPDATE public.tenants SET duplicate_events=duplicate_events+1
 WHERE id=meter_api.current_tenant()
$$;

ALTER FUNCTION meter_api.current_tenant() OWNER TO meter_control;
ALTER FUNCTION meter_api.authenticate(text) OWNER TO meter_control;
ALTER FUNCTION meter_api.demo_metadata() OWNER TO meter_control;
ALTER FUNCTION meter_api.create_sandbox(text) OWNER TO meter_control;
ALTER FUNCTION meter_api.count_duplicate() OWNER TO meter_control;
ALTER FUNCTION meter_api.admit_request(text,text) OWNER TO meter_control;
-- Signed webhooks. Request code reads its own rows through row security and may insert endpoints and
-- outbox rows; every other change goes through the reviewed functions below. The dispatcher login
-- can execute exactly two of them and has no table access at all.
GRANT SELECT, INSERT, UPDATE, DELETE ON public.webhook_endpoints, public.webhook_outbox,
 public.webhook_attempts, public.webhook_inbox TO meter_control;

CREATE OR REPLACE FUNCTION meter_api.claim_deliveries(batch integer, lease_seconds integer)
RETURNS TABLE(tenant_id text, event_id text, endpoint_id text, url text, secret text, event_type text,
              payload jsonb, attempt integer, lease_token text)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog
AS $$
#variable_conflict use_column
BEGIN
 IF batch IS NULL OR batch NOT BETWEEN 1 AND 50 OR lease_seconds IS NULL OR lease_seconds NOT BETWEEN 1 AND 300 THEN
   RAISE EXCEPTION 'Invalid claim bounds' USING ERRCODE='22023';
 END IF;
 -- A lease that expired on the final attempt has no recorded result; stop instead of retrying forever.
 -- Select first: RETURNING after the UPDATE would give the cleared lease time, not the expired one.
 WITH stuck AS (
   SELECT o.tenant_id, o.event_id, o.endpoint_id, o.attempts, o.lease_until FROM public.webhook_outbox o
   WHERE o.status='pending' AND o.attempts >= o.attempt_limit AND o.lease_until < clock_timestamp()
   FOR UPDATE SKIP LOCKED
 ), marked AS (
   UPDATE public.webhook_outbox o SET status='dead', lease_token=NULL, lease_until=NULL,
          last_error='No result was recorded for the final attempt before its lease expired'
   FROM stuck s WHERE o.tenant_id=s.tenant_id AND o.event_id=s.event_id AND o.endpoint_id=s.endpoint_id
 )
 INSERT INTO public.webhook_attempts
 SELECT s.tenant_id, s.event_id, s.endpoint_id, s.attempts, s.lease_until, 0, NULL,
        'lease expired without a recorded result; the receiver may have it', 'dead' FROM stuck s
 ON CONFLICT DO NOTHING;
 RETURN QUERY
 WITH due AS (
   SELECT o.tenant_id, o.event_id, o.endpoint_id, o.attempts, o.lease_until FROM public.webhook_outbox o
   WHERE o.status='pending' AND o.next_attempt_at <= clock_timestamp() AND o.attempts < o.attempt_limit
     AND (o.lease_until IS NULL OR o.lease_until < clock_timestamp())
   ORDER BY o.next_attempt_at, o.event_id LIMIT batch
   FOR UPDATE SKIP LOCKED
 ), lost AS (
   -- The previous holder never reported back (it crashed after or during the send). Keep that visible.
   INSERT INTO public.webhook_attempts
   SELECT d.tenant_id, d.event_id, d.endpoint_id, d.attempts, d.lease_until, 0, NULL,
          'lease expired without a recorded result; the receiver may have it', 'retry'
   FROM due d WHERE d.lease_until IS NOT NULL AND d.attempts > 0
   ON CONFLICT DO NOTHING
 ), claimed AS (
   UPDATE public.webhook_outbox o
   SET attempts=o.attempts+1, lease_token=gen_random_uuid()::text,
       lease_until=clock_timestamp()+make_interval(secs => lease_seconds)
   FROM due d
   WHERE o.tenant_id=d.tenant_id AND o.event_id=d.event_id AND o.endpoint_id=d.endpoint_id
   RETURNING o.tenant_id, o.event_id, o.endpoint_id, o.event_type, o.payload, o.attempts, o.lease_token
 )
 SELECT c.tenant_id, c.event_id, c.endpoint_id, e.url, e.secret, c.event_type, c.payload, c.attempts, c.lease_token
 FROM claimed c JOIN public.webhook_endpoints e ON e.tenant_id=c.tenant_id AND e.id=c.endpoint_id;
END
$$;

CREATE OR REPLACE FUNCTION meter_api.finish_delivery(p_tenant text, p_event text, p_endpoint text, p_lease text,
  p_started timestamptz, p_duration_ms integer, p_status integer, p_error text, p_retry_seconds double precision)
RETURNS text
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog
AS $$
DECLARE current_row public.webhook_outbox%ROWTYPE; result text;
BEGIN
 SELECT * INTO current_row FROM public.webhook_outbox o
 WHERE o.tenant_id=p_tenant AND o.event_id=p_event AND o.endpoint_id=p_endpoint
   AND o.lease_token=p_lease AND o.status='pending'
 FOR UPDATE;
 IF NOT FOUND THEN
   RETURN NULL; -- the lease was lost to another dispatcher; its result wins
 END IF;
 result := CASE WHEN p_status BETWEEN 200 AND 299 THEN 'delivered'
                WHEN current_row.attempts >= current_row.attempt_limit THEN 'dead' ELSE 'retry' END;
 INSERT INTO public.webhook_attempts
 VALUES (p_tenant, p_event, p_endpoint, current_row.attempts, coalesce(p_started, clock_timestamp()),
         greatest(coalesce(p_duration_ms, 0), 0), p_status, left(p_error, 300), result)
 ON CONFLICT DO NOTHING;
 UPDATE public.webhook_outbox o
 SET status=CASE result WHEN 'retry' THEN 'pending' ELSE result END,
     lease_token=NULL, lease_until=NULL, last_status=p_status, last_error=left(p_error, 300),
     delivered_at=CASE WHEN result='delivered' THEN clock_timestamp() ELSE o.delivered_at END,
     next_attempt_at=CASE WHEN result='retry'
       THEN clock_timestamp()+make_interval(secs => least(greatest(coalesce(p_retry_seconds, 0), 0), 86400))
       ELSE o.next_attempt_at END
 WHERE o.tenant_id=p_tenant AND o.event_id=p_event AND o.endpoint_id=p_endpoint;
 RETURN result;
END
$$;

CREATE OR REPLACE FUNCTION meter_api.redeliver(p_event text, p_endpoint text) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog
AS $$
DECLARE changed integer;
BEGIN
 UPDATE public.webhook_outbox o
 SET status='pending', next_attempt_at=clock_timestamp(), lease_token=NULL, lease_until=NULL,
     attempt_limit=o.attempts+8
 WHERE o.tenant_id=meter_api.current_tenant() AND o.event_id=p_event AND o.endpoint_id=p_endpoint
   AND o.status IN ('dead','delivered') AND o.attempts+8 <= 64;
 GET DIAGNOSTICS changed = ROW_COUNT;
 RETURN changed = 1;
END
$$;

CREATE OR REPLACE FUNCTION meter_api.inbox_store(p_endpoint text, p_id text, p_timestamp text, p_signature text,
  p_body text) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog
AS $$
DECLARE owner text;
BEGIN
 IF p_body IS NULL OR octet_length(p_body) > 8192 OR length(coalesce(p_id, '')) > 128
    OR length(coalesce(p_timestamp, '')) > 32 OR length(coalesce(p_signature, '')) > 1024 THEN
   RAISE EXCEPTION 'Inbox message exceeds its bounds' USING ERRCODE='22023';
 END IF;
 SELECT e.tenant_id INTO owner FROM public.webhook_endpoints e WHERE e.id=p_endpoint AND e.inbox;
 IF owner IS NULL THEN
   RETURN false;
 END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended(p_endpoint, 7));
 INSERT INTO public.webhook_inbox(tenant_id, endpoint_id, webhook_id, webhook_timestamp, webhook_signature, body)
 VALUES (owner, p_endpoint, p_id, p_timestamp, p_signature, p_body);
 DELETE FROM public.webhook_inbox i WHERE i.endpoint_id=p_endpoint AND i.id <= (
   SELECT k.id FROM public.webhook_inbox k WHERE k.endpoint_id=p_endpoint ORDER BY k.id DESC OFFSET 50 LIMIT 1);
 RETURN true;
END
$$;

ALTER FUNCTION meter_api.claim_deliveries(integer,integer) OWNER TO meter_control;
ALTER FUNCTION meter_api.finish_delivery(text,text,text,text,timestamptz,integer,integer,text,double precision) OWNER TO meter_control;
ALTER FUNCTION meter_api.redeliver(text,text) OWNER TO meter_control;
ALTER FUNCTION meter_api.inbox_store(text,text,text,text,text) OWNER TO meter_control;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA meter_api FROM PUBLIC;
-- A pre-existing helper must not become an accidental HTTP capability.
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA meter_api FROM meter_api_runtime;
GRANT EXECUTE ON FUNCTION meter_api.current_tenant(), meter_api.authenticate(text),
 meter_api.demo_metadata(), meter_api.create_sandbox(text), meter_api.count_duplicate(),
 meter_api.admit_request(text,text), meter_api.redeliver(text,text),
 meter_api.inbox_store(text,text,text,text,text) TO meter_api_runtime;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM meter_dispatch;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA meter_api FROM meter_dispatch;
GRANT USAGE ON SCHEMA meter_api TO meter_dispatch;
GRANT EXECUTE ON FUNCTION meter_api.claim_deliveries(integer,integer),
 meter_api.finish_delivery(text,text,text,text,timestamptz,integer,integer,text,double precision) TO meter_dispatch;
REVOKE CREATE ON SCHEMA meter_api FROM meter_api_runtime, meter_control;

-- app.tenant_id is deliberately ignored. A caller must know the account's
-- unguessable bearer token; choosing a tenant UUID is not authentication.
DO $$
DECLARE relation text;
BEGIN
 FOREACH relation IN ARRAY ARRAY['usage_events','prices','statements','product_events',
   'webhook_endpoints','webhook_outbox','webhook_attempts','webhook_inbox'] LOOP
   EXECUTE format('DROP POLICY IF EXISTS api_read ON public.%I', relation);
   EXECUTE format('DROP POLICY IF EXISTS api_insert ON public.%I', relation);
   EXECUTE format('DROP POLICY IF EXISTS control_rows ON public.%I', relation);
   IF relation LIKE 'webhook\_%' THEN
     -- Webhook rows hold signing secrets and delivery history: only the owning account reads them.
     EXECUTE format('CREATE POLICY api_read ON public.%I FOR SELECT TO meter_api_runtime USING '
        || '(tenant_id=meter_api.current_tenant())', relation);
   ELSE
     EXECUTE format('CREATE POLICY api_read ON public.%I FOR SELECT TO meter_api_runtime USING '
        || '(tenant_id=meter_api.current_tenant() OR (tenant_id=''demo'' AND current_setting(''app.demo_read'',true)=''on''))', relation);
   END IF;
   EXECUTE format('CREATE POLICY control_rows ON public.%I TO meter_control USING (true) WITH CHECK (true)', relation);
   EXECUTE format('GRANT SELECT ON public.%I TO meter_api_runtime', relation);
   IF relation NOT IN ('prices','webhook_attempts','webhook_inbox') THEN
     EXECUTE format('CREATE POLICY api_insert ON public.%I FOR INSERT TO meter_api_runtime WITH CHECK (tenant_id=meter_api.current_tenant())', relation);
     EXECUTE format('GRANT INSERT ON public.%I TO meter_api_runtime', relation);
   END IF;
 END LOOP;
END
$$;
