"""Credential-separated request path with token-derived PostgreSQL row scope."""

import hashlib
import secrets
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

from store import Capacity, Store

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
                for relation in ("usage_events", "prices", "statements", "product_events"):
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
                    "SELECT count(*) AS n FROM pg_class WHERE oid IN ('public.usage_events'::regclass,'public.prices'::regclass,'public.statements'::regclass,'public.product_events'::regclass) AND relrowsecurity AND relforcerowsecurity"
                ).fetchone()["n"]
                if enforced != 4:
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
        with self.tenant(tenant_id) as conn:
            conn.execute("SELECT meter_api.count_duplicate()")
