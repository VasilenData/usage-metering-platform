"""Credential-separated request path with token-derived PostgreSQL row scope."""

import hashlib
import json
import re
import secrets
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

import webhooks
from store import WEBHOOK_TABLES, Capacity, Store

LEDGER_TABLES = ("usage_events", "prices", "statements", "product_events")
ENDPOINT_ID = re.compile(r"^we_[0-9a-f]{32}$")
MESSAGE_ID = re.compile(r"^msg_[0-9a-f]{32}$")

# Applied at connection startup so every path, pooled or not, has the same budget.
CONNECTION_SETTINGS = {
    "row_factory": dict_row,
    "connect_timeout": 10,
    "options": "-c statement_timeout=5000 -c lock_timeout=2000",
}


def open_pool(runtime_url, max_size, *, timeout=5.0):
    """Reuse authenticated runtime connections instead of opening one per call.

    Measured cause of the old ceiling: about 3.2 new connections per request
    against a server that accepted about 510 new connections a second. Request
    state is transaction-local (SET LOCAL, set_config(..., true), xact advisory
    locks), so nothing leaks to the next borrower. PoolTimeout subclasses
    psycopg.OperationalError, so admission still fails closed with 503.
    """
    from psycopg_pool import ConnectionPool

    return ConnectionPool(
        runtime_url,
        kwargs=dict(CONNECTION_SETTINGS),
        min_size=min(2, max_size),
        max_size=max_size,
        timeout=timeout,
        check=ConnectionPool.check_connection,
        name="meter-runtime",
        open=True,
    )


class RuntimeStore(Store):
    def __init__(self, runtime_url, *, verify=True, pool=None):
        # Do not invoke Store.__init__: it is administrative offline tooling.
        self.runtime_url = runtime_url
        self.pool = pool
        self.token = None
        self.tenant_id = None
        self.demo_read = False
        if verify:
            with self.connection() as conn:
                role = conn.execute(
                    "SELECT current_user AS name,rolsuper,rolcreatedb,rolcreaterole,rolbypassrls,rolreplication FROM pg_roles WHERE rolname=current_user"
                ).fetchone()
                if role["name"] != "meter_api_runtime" or any(
                    role[k]
                    for k in ("rolsuper", "rolcreatedb", "rolcreaterole", "rolbypassrls", "rolreplication")
                ):
                    raise ValueError("HTTP runtime requires the dedicated restricted meter_api_runtime login")
                if conn.execute(
                    "SELECT 1 FROM pg_auth_members WHERE member=(SELECT oid FROM pg_roles WHERE rolname=current_user)"
                ).fetchone():
                    raise ValueError("HTTP runtime must not inherit or assume another role")
                if conn.execute(
                    "SELECT 1 FROM pg_class WHERE relowner=(SELECT oid FROM pg_roles WHERE rolname=current_user) AND relnamespace='public'::regnamespace"
                ).fetchone():
                    raise ValueError("HTTP runtime must not own application relations")
                if conn.execute(
                    "SELECT has_schema_privilege(current_user,'public','CREATE') OR has_schema_privilege(current_user,'meter_api','CREATE') OR has_database_privilege(current_user,current_database(),'CREATE') AS unsafe"
                ).fetchone()["unsafe"]:
                    raise ValueError("HTTP runtime must not create database/schema objects")
                if conn.execute(
                    "SELECT has_any_column_privilege(current_user,'public.tenants','SELECT,INSERT,UPDATE,REFERENCES') OR has_table_privilege(current_user,'public.prices','INSERT,UPDATE,DELETE,TRUNCATE') AS unsafe"
                ).fetchone()["unsafe"]:
                    raise ValueError("HTTP runtime has unexpected control-plane table permissions")
                if conn.execute(
                    "SELECT has_table_privilege(current_user,'public.tenants','DELETE,TRUNCATE,TRIGGER') AS unsafe"
                ).fetchone()["unsafe"]:
                    raise ValueError("HTTP runtime must not modify the account registry")
                for relation in ("usage_events", "prices", "statements", "product_events", *WEBHOOK_TABLES):
                    if conn.execute(
                        "SELECT has_table_privilege(current_user,%s,'UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') "
                        "OR has_any_column_privilege(current_user,%s,'UPDATE,REFERENCES') AS unsafe",
                        ("public." + relation, "public." + relation),
                    ).fetchone()["unsafe"]:
                        raise ValueError("HTTP runtime has unexpected mutable ledger permissions")
                functions = conn.execute(
                    "SELECT p.proname,p.proargtypes::text AS arguments,p.prosecdef,p.proconfig,"
                    "r.rolname,r.rolcanlogin,r.rolsuper,r.rolbypassrls,r.rolreplication "
                    "FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
                    "JOIN pg_roles r ON r.oid=p.proowner WHERE n.nspname='meter_api' "
                    "AND has_function_privilege(current_user,p.oid,'EXECUTE')"
                ).fetchall()
                expected = {
                    ("admit_request", "25 25"),
                    ("current_tenant", ""),
                    ("authenticate", "25"),
                    ("demo_metadata", ""),
                    ("create_sandbox", "25"),
                    ("count_duplicate", ""),
                    ("redeliver", "25 25"),
                    ("inbox_store", "25 25 25 25 25"),
                }
                if {(f["proname"], f["arguments"]) for f in functions} != expected or any(
                    not f["prosecdef"]
                    or f["proconfig"] != ["search_path=pg_catalog"]
                    or f["rolname"] != "meter_control"
                    or any(f[k] for k in ("rolcanlogin", "rolsuper", "rolbypassrls", "rolreplication"))
                    for f in functions
                ):
                    raise ValueError("HTTP runtime requires exactly the reviewed control functions")
                if conn.execute(
                    "SELECT has_table_privilege(current_user,'meter_api.admission_windows',"
                    "'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR "
                    "has_any_column_privilege(current_user,'meter_api.admission_windows',"
                    "'SELECT,INSERT,UPDATE,REFERENCES') AS unsafe"
                ).fetchone()["unsafe"]:
                    raise ValueError("HTTP runtime must not access admission state directly")
                enforced = conn.execute(
                    "SELECT count(*) AS n FROM pg_class WHERE relnamespace='public'::regnamespace AND relname = ANY(%s) "
                    "AND relrowsecurity AND relforcerowsecurity",
                    (list(LEDGER_TABLES + WEBHOOK_TABLES),),
                ).fetchone()["n"]
                if enforced != len(LEDGER_TABLES + WEBHOOK_TABLES):
                    raise ValueError("HTTP runtime requires enforced row security on all ledger relations")
                if not conn.execute("SELECT * FROM meter_api.demo_metadata()").fetchone():
                    raise ValueError("Run the explicit administrative bootstrap before starting HTTP")

    def connection(self):
        # Apply the budget at connection startup, including provisioning, health
        # and privilege inspection. Per-method SET LOCAL left those paths unbounded.
        if self.pool is not None:
            return self.pool.connection()
        return psycopg.connect(self.runtime_url, **CONNECTION_SETTINGS)

    def admin(self):
        raise PermissionError("Administrative operations are unavailable to the HTTP runtime")

    def provision_price(self, *args, **kwargs):
        raise PermissionError("Price provisioning belongs to the offline control plane")

    def scoped(self, token=None, *, demo=False):
        result = RuntimeStore(self.runtime_url, verify=False, pool=self.pool)
        result.token = token
        result.demo_read = demo
        result.tenant_id = "demo" if demo else None
        return result

    def authenticate(self, token):
        if not isinstance(token, str) or not 1 <= len(token) <= 256:
            return None
        with self.connection() as conn:
            conn.execute("SET LOCAL statement_timeout='5s'")
            return conn.execute("SELECT * FROM meter_api.authenticate(%s)", (token,)).fetchone()

    def admit(self, token, peer):
        with self.connection() as conn:
            conn.execute("SET LOCAL statement_timeout='5s'")
            conn.execute("SET LOCAL lock_timeout='2s'")
            return conn.execute("SELECT meter_api.admit_request(%s,%s) AS allowed", (token, peer)).fetchone()[
                "allowed"
            ]

    @contextmanager
    def tenant(self, tenant_id):
        with self.connection() as conn:
            conn.execute("SET LOCAL statement_timeout='5s'")
            conn.execute("SELECT set_config('app.bearer_token',%s,true)", (self.token or "",))
            conn.execute("SELECT set_config('app.demo_read',%s,true)", ("on" if self.demo_read else "off",))
            current = conn.execute("SELECT meter_api.current_tenant() AS id").fetchone()["id"]
            if current != tenant_id and not (self.demo_read and tenant_id == "demo"):
                raise ValueError("Account scope is unavailable or expired")
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (tenant_id,))
            yield conn

    def create_tenant(self, *, demo=False):
        if demo or self.token is not None or self.demo_read:
            raise PermissionError("Runtime may provision only a fresh disposable sandbox")
        token = secrets.token_urlsafe(32)
        try:
            with self.connection() as conn:
                tenant = conn.execute(
                    "SELECT * FROM meter_api.create_sandbox(%s)",
                    (hashlib.sha256(token.encode()).hexdigest(),),
                ).fetchone()
        except psycopg.errors.RaiseException as error:
            raise Capacity("Demo capacity reached; try after a sandbox expires") from error
        self.token, self.tenant_id = token, tenant["id"]
        return tenant, token

    def describe(self, tenant_id):
        if self.demo_read and tenant_id == "demo":
            with self.connection() as conn:
                return conn.execute("SELECT * FROM meter_api.demo_metadata()").fetchone()
        result = self.authenticate(self.token)
        if not result or result["id"] != tenant_id:
            raise ValueError("Account scope is unavailable or expired")
        return result

    def _duplicate(self, tenant_id):
        self._duplicates(tenant_id, 1)

    def _duplicates(self, tenant_id, count):
        # The reviewed definer function adds one per call; a batch calls it once per duplicate, in one statement.
        with self.tenant(tenant_id) as conn:
            conn.execute("SELECT meter_api.count_duplicate() FROM generate_series(1, %s)", (count,))

    # --- Signed webhooks ------------------------------------------------------------------------------------
    # Reads go through row security; inserts are limited to the caller's account by policy; every other change
    # goes through a reviewed definer function. Delivery itself happens in the separate dispatcher login.

    def create_endpoint(self, tenant_id, *, url=None, inbox=False, public_url=None):
        endpoint_id = webhooks.new_endpoint_id()
        if inbox:
            if not public_url:
                raise ValueError("The built-in test inbox is not configured on this server")
            url = f"{public_url.rstrip('/')}/api/hooks/inbox/{endpoint_id}"
        elif url is None:
            raise ValueError("Give an https URL, or ask for the built-in test inbox")
        webhooks.check_url(url)
        secret = webhooks.new_secret()
        with self.tenant(tenant_id) as conn:
            if (
                conn.execute("SELECT count(*) AS n FROM webhook_endpoints").fetchone()["n"]
                >= webhooks.MAX_ENDPOINTS
            ):
                raise Capacity(f"A sandbox can register at most {webhooks.MAX_ENDPOINTS} webhook endpoints")
            row = conn.execute(
                "INSERT INTO webhook_endpoints(tenant_id,id,url,secret,inbox) VALUES(%s,%s,%s,%s,%s) "
                "RETURNING id,url,inbox,created_at",
                (tenant_id, endpoint_id, url, secret, bool(inbox)),
            ).fetchone()
        # The secret is returned once, at creation, like most providers do.
        return {**row, "secret": secret}

    def list_endpoints(self, tenant_id):
        with self.tenant(tenant_id) as conn:
            return conn.execute(
                "SELECT e.id,e.url,e.inbox,e.created_at,left(e.secret,10)||'...' AS secret_hint,"
                "count(o.*) FILTER (WHERE o.status='pending') AS pending,"
                "count(o.*) FILTER (WHERE o.status='delivered') AS delivered,"
                "count(o.*) FILTER (WHERE o.status='dead') AS dead "
                "FROM webhook_endpoints e LEFT JOIN webhook_outbox o ON o.tenant_id=e.tenant_id AND o.endpoint_id=e.id "
                "GROUP BY e.tenant_id,e.id ORDER BY e.created_at"
            ).fetchall()

    def enqueue_test(self, tenant_id, endpoint_id):
        if not ENDPOINT_ID.match(endpoint_id or ""):
            raise LookupError("Unknown webhook endpoint")
        with self.tenant(tenant_id) as conn:
            if not conn.execute("SELECT 1 FROM webhook_endpoints WHERE id=%s", (endpoint_id,)).fetchone():
                raise LookupError("Unknown webhook endpoint")
            data = {"message": "Test event from Meterwork. Verify the signature, then return any 2xx status."}
            return {
                "event_id": webhooks.enqueue(conn, tenant_id, "webhook.test", data, endpoint_id=endpoint_id)
            }

    def deliveries(self, tenant_id, *, limit=50):
        with self.tenant(tenant_id) as conn:
            return conn.execute(
                "SELECT o.event_id,o.endpoint_id,o.event_type,o.status,o.attempts,o.attempt_limit,o.created_at,"
                "o.next_attempt_at,o.delivered_at,o.last_status,o.last_error,o.payload,"
                "coalesce((SELECT json_agg(json_build_object('attempt',a.attempt,'started_at',a.started_at,"
                "'duration_ms',a.duration_ms,'http_status',a.http_status,'error',a.error,'outcome',a.outcome) "
                "ORDER BY a.attempt) FROM webhook_attempts a WHERE a.tenant_id=o.tenant_id AND a.event_id=o.event_id "
                "AND a.endpoint_id=o.endpoint_id),'[]'::json) AS attempt_log "
                "FROM webhook_outbox o ORDER BY o.created_at DESC, o.event_id LIMIT %s",
                (max(1, min(int(limit), 100)),),
            ).fetchall()

    def redeliver(self, tenant_id, event_id, endpoint_id):
        if not MESSAGE_ID.match(event_id or "") or not ENDPOINT_ID.match(endpoint_id or ""):
            raise LookupError("Unknown delivery")
        with self.tenant(tenant_id) as conn:
            if not conn.execute(
                "SELECT 1 FROM webhook_outbox WHERE event_id=%s AND endpoint_id=%s", (event_id, endpoint_id)
            ).fetchone():
                raise LookupError("Unknown delivery")
            if not conn.execute(
                "SELECT meter_api.redeliver(%s,%s) AS ok", (event_id, endpoint_id)
            ).fetchone()["ok"]:
                raise ValueError(
                    "Only delivered or dead-lettered messages can be sent again, up to 64 attempts"
                )
        return {"event_id": event_id, "endpoint_id": endpoint_id, "status": "pending"}

    def inbox(self, tenant_id, endpoint_id):
        """Messages the built-in test inbox received, each checked against the endpoint's secret."""
        if not ENDPOINT_ID.match(endpoint_id or ""):
            raise LookupError("Unknown webhook endpoint")
        with self.tenant(tenant_id) as conn:
            endpoint = conn.execute(
                "SELECT secret,inbox FROM webhook_endpoints WHERE id=%s", (endpoint_id,)
            ).fetchone()
            if not endpoint or not endpoint["inbox"]:
                raise LookupError("Unknown inbox endpoint")
            rows = conn.execute(
                "SELECT id,received_at,webhook_id,webhook_timestamp,webhook_signature,body FROM webhook_inbox "
                "WHERE endpoint_id=%s ORDER BY id DESC LIMIT 50",
                (endpoint_id,),
            ).fetchall()
        result = []
        for row in rows:
            headers = {
                "webhook-id": row["webhook_id"] or "",
                "webhook-timestamp": row["webhook_timestamp"] or "",
                "webhook-signature": row["webhook_signature"] or "",
            }
            try:
                # Freshness is judged at arrival time, so an old message still shows as authentic later.
                webhooks.verify(endpoint["secret"], headers, row["body"], now=row["received_at"].timestamp())
                verdict, reason = True, None
            except (webhooks.InvalidSignature, ValueError) as error:
                verdict, reason = False, str(error)
            try:
                body = json.loads(row["body"])
            except ValueError:
                body = row["body"]
            result.append(
                {
                    "received_at": row["received_at"],
                    "webhook_id": row["webhook_id"],
                    "signature_valid": verdict,
                    "rejection": reason,
                    "body": body,
                }
            )
        return result

    def inbox_receive(self, endpoint_id, headers, body):
        """Unauthenticated receiver for the built-in test inbox. Returns False for an unknown endpoint."""
        if not ENDPOINT_ID.match(endpoint_id or ""):
            return False
        values = [headers.get(name) for name in ("webhook-id", "webhook-timestamp", "webhook-signature")]
        limits = (128, 32, 1024)
        if any(value is not None and len(value) > limit for value, limit in zip(values, limits, strict=True)):
            raise ValueError("Webhook headers exceed their size limits")
        with self.connection() as conn:
            return conn.execute(
                "SELECT meter_api.inbox_store(%s,%s,%s,%s,%s) AS stored", (endpoint_id, *values, body)
            ).fetchone()["stored"]
