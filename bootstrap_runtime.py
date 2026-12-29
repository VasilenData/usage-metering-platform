"""Explicit administrative bootstrap. Never imported by the HTTP application."""

import os
from pathlib import Path

from psycopg import sql

from demo import seed
from store import Store


def configure_runtime(admin_url, runtime_password, dispatch_password=None):
    """Reapply reviewed access without initializing, seeding or rewriting data.

    Used while a restored database is closed to application connections. Roles
    are cluster-global: run only in the explicitly isolated deployment/test
    cluster whose runtime credential is being provisioned.
    """
    if not isinstance(runtime_password, str) or len(runtime_password) < 24:
        raise ValueError("Use a runtime password of at least 24 characters")
    if dispatch_password is not None and (
        not isinstance(dispatch_password, str) or len(dispatch_password) < 24
    ):
        raise ValueError("Use a dispatcher password of at least 24 characters")
    store = Store(admin_url, initialize=False)
    with store.admin() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(87326003)")
        for role, login in (("meter_control", False), ("meter_api_runtime", True), ("meter_dispatch", True)):
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone():
                conn.execute(
                    sql.SQL(
                        "CREATE ROLE {} {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS NOREPLICATION"
                    ).format(sql.Identifier(role), sql.SQL("LOGIN" if login else "NOLOGIN"))
                )
            flags = conn.execute(
                "SELECT rolsuper,rolcreatedb,rolcreaterole,rolbypassrls,rolreplication,rolcanlogin FROM pg_roles WHERE rolname=%s",
                (role,),
            ).fetchone()
            if (
                any(
                    flags[key]
                    for key in ("rolsuper", "rolcreatedb", "rolcreaterole", "rolbypassrls", "rolreplication")
                )
                or flags["rolcanlogin"] != login
            ):
                raise ValueError("Existing role has unexpected privilege flags; review it explicitly")
            if conn.execute(
                "SELECT 1 FROM pg_auth_members WHERE member=(SELECT oid FROM pg_roles WHERE rolname=%s)",
                (role,),
            ).fetchone():
                raise ValueError("Dedicated runtime/control role must have no role memberships")
        conn.execute(
            sql.SQL("ALTER ROLE meter_api_runtime PASSWORD {}").format(sql.Literal(runtime_password))
        )
        # The webhook dispatcher logs in separately; without a password it cannot log in at all.
        if dispatch_password is not None:
            conn.execute(
                sql.SQL("ALTER ROLE meter_dispatch PASSWORD {}").format(sql.Literal(dispatch_password))
            )
        # Additive and idempotent: an existing or restored database gains the webhook tables here.
        conn.execute(Path(__file__).with_name("webhook_schema.sql").read_text(encoding="utf-8"))
        borrowed = _borrow_control_ownership(conn)
        conn.execute(Path(__file__).with_name("runtime_schema.sql").read_text(encoding="utf-8"))
        _return_control_ownership(conn, borrowed)
    return store


def _borrow_control_ownership(conn):
    """Let a managed-cloud owner re-run the reviewed script, for this transaction only.

    Re-creating functions and tables that meter_control already owns needs that owner's rights. A superuser has
    them. A managed owner such as Neon's (CREATEROLE, created the roles with createrole_self_grant=set) may only
    SET ROLE meter_control, so the second run failed with "must be owner". It holds ADMIN on the role, so it can
    inherit it briefly. Returns the previous grant so the caller restores it exactly before commit; an error
    rolls the whole transaction back, grant included.
    """
    if conn.execute("SELECT pg_has_role(current_user, 'meter_control', 'USAGE') AS inherits").fetchone()[
        "inherits"
    ]:
        return None
    previous = conn.execute(
        "SELECT inherit_option FROM pg_auth_members WHERE roleid='meter_control'::regrole "
        "AND member=current_user::regrole AND grantor=current_user::regrole"
    ).fetchone()
    conn.execute("GRANT meter_control TO CURRENT_USER WITH INHERIT TRUE")
    return {"existed": previous is not None, "inherit": bool(previous and previous["inherit_option"])}


def _return_control_ownership(conn, borrowed):
    if borrowed is None:
        return
    if borrowed["existed"]:
        option = sql.SQL("TRUE" if borrowed["inherit"] else "FALSE")
        conn.execute(sql.SQL("GRANT meter_control TO CURRENT_USER WITH INHERIT {}").format(option))
    else:
        conn.execute("REVOKE meter_control FROM CURRENT_USER GRANTED BY CURRENT_USER")


def bootstrap(admin_url, runtime_password, dispatch_password=None):
    if not isinstance(runtime_password, str) or len(runtime_password) < 24:
        raise ValueError("Use a runtime password of at least 24 characters")
    store = Store(admin_url)
    seed(store)
    return configure_runtime(admin_url, runtime_password, dispatch_password)


if __name__ == "__main__":
    bootstrap(
        os.environ["ADMIN_DATABASE_URL"],
        os.environ["METER_RUNTIME_PASSWORD"],
        os.environ.get("METER_DISPATCH_PASSWORD"),
    )
    print("Administrative bootstrap completed; no credential values emitted")
