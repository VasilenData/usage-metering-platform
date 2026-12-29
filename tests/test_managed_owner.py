"""Re-running the access upgrade as a managed-cloud database owner, not a superuser.

Neon's owner role has CREATEROLE and BYPASSRLS, inherits pg_read_all_data/pg_write_all_data/pg_maintain, holds
ADMIN on the roles it created and, with createrole_self_grant=set, may SET ROLE meter_control without inheriting
its rights. Every other test bootstraps as a superuser, which hid a failure: the second configure_runtime run
stopped at "must be owner of table admission_windows", so a deployed database could not be upgraded.
"""

import os
import uuid

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

import webhooks
from bootstrap_runtime import bootstrap, configure_runtime
from runtime_store import RuntimeStore
from store import Store

RUNTIME_PASSWORD = "ci-runtime-disposable-only-20261113"
DISPATCH_PASSWORD = "ci-dispatch-disposable-only-20261229"
OWNER_PASSWORD = "ci-managed-owner-disposable-only-20261229"
ROLES = (
    ("meter_control", False),
    ("meter_api_runtime", True),
    ("meter_dispatch", True),
    ("meter_runtime", True),
)


@pytest.fixture
def managed():
    admin_url = os.environ["TEST_DATABASE_URL"]
    assert conninfo_to_dict(admin_url).get("dbname", "").endswith("_test")
    suffix = uuid.uuid4().hex[:12]
    owner, database = f"meter_managed_owner_{suffix}", f"meter_managed_{suffix}_test"
    with psycopg.connect(admin_url, autocommit=True) as conn:
        for role, login in ROLES:  # cluster-wide; created here if this test runs first
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone():
                conn.execute(
                    sql.SQL(
                        "CREATE ROLE {} {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS NOREPLICATION"
                    ).format(sql.Identifier(role), sql.SQL("LOGIN" if login else "NOLOGIN"))
                )
        conn.execute(
            sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER CREATEROLE BYPASSRLS PASSWORD {}").format(
                sql.Identifier(owner), sql.Literal(OWNER_PASSWORD)
            )
        )
        conn.execute(
            sql.SQL("GRANT pg_read_all_data, pg_write_all_data, pg_maintain TO {}").format(
                sql.Identifier(owner)
            )
        )
        for role, _ in ROLES:
            conn.execute(
                sql.SQL("GRANT {} TO {} WITH ADMIN TRUE, INHERIT FALSE, SET FALSE").format(
                    sql.Identifier(role), sql.Identifier(owner)
                )
            )
        conn.execute(
            sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(database), sql.Identifier(owner))
        )
        url = make_conninfo(admin_url, dbname=database, user=owner, password=OWNER_PASSWORD)
        try:
            with psycopg.connect(url, autocommit=True) as owner_conn:
                # What createrole_self_grant=set leaves behind: SET ROLE allowed, rights not inherited.
                owner_conn.execute("GRANT meter_control TO CURRENT_USER WITH INHERIT FALSE, SET TRUE")
            yield url, owner
        finally:
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(owner)))
            # The legacy role's password is derived from the admin login; put back the superuser-derived one.
            legacy = conninfo_to_dict(Store(admin_url, initialize=False).runtime_url)["password"]
            conn.execute(sql.SQL("ALTER ROLE meter_runtime PASSWORD {}").format(sql.Literal(legacy)))


def control_grants(url, owner):
    with psycopg.connect(url, row_factory=dict_row) as conn:
        return conn.execute(
            "SELECT g.rolname AS grantor, a.admin_option, a.inherit_option, a.set_option FROM pg_auth_members a "
            "JOIN pg_roles g ON g.oid=a.grantor WHERE a.roleid='meter_control'::regrole AND a.member=%s::regrole "
            "ORDER BY 1",
            (owner,),
        ).fetchall()


def test_a_managed_owner_can_upgrade_an_existing_database_and_keeps_its_grants(managed):
    url, owner = managed
    bootstrap(url, RUNTIME_PASSWORD, DISPATCH_PASSWORD)
    before = control_grants(url, owner)
    assert not any(row["inherit_option"] for row in before)

    configure_runtime(url, RUNTIME_PASSWORD, DISPATCH_PASSWORD)  # the upgrade path; failed before the fix
    configure_runtime(url, RUNTIME_PASSWORD, DISPATCH_PASSWORD)

    assert control_grants(url, owner) == before  # inherit was borrowed for the transaction only
    with psycopg.connect(url, row_factory=dict_row) as conn:
        owners = conn.execute(
            "SELECT DISTINCT pg_get_userbyid(p.proowner) AS owner, count(*) OVER () AS functions FROM pg_proc p "
            "JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='meter_api'"
        ).fetchall()
        assert [(row["owner"], row["functions"]) for row in owners] == [("meter_control", 10)]
    RuntimeStore(make_conninfo(url, user="meter_api_runtime", password=RUNTIME_PASSWORD))
    dispatch_url = make_conninfo(url, user="meter_dispatch", password=DISPATCH_PASSWORD)
    with psycopg.connect(dispatch_url, row_factory=dict_row) as conn:
        webhooks.verify_dispatch_role(conn)


def test_a_failed_upgrade_leaves_the_owner_grant_unchanged(managed, monkeypatch):
    url, owner = managed
    bootstrap(url, RUNTIME_PASSWORD, DISPATCH_PASSWORD)
    before = control_grants(url, owner)
    import bootstrap_runtime

    original = bootstrap_runtime._return_control_ownership

    def fail(conn, borrowed):
        assert borrowed is not None  # the managed owner really had to borrow
        raise RuntimeError("simulated failure before commit")

    monkeypatch.setattr(bootstrap_runtime, "_return_control_ownership", fail)
    with pytest.raises(RuntimeError):
        configure_runtime(url, RUNTIME_PASSWORD, DISPATCH_PASSWORD)
    monkeypatch.setattr(bootstrap_runtime, "_return_control_ownership", original)
    assert control_grants(url, owner) == before
