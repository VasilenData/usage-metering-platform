import asyncio
import os
import threading

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg_pool import PoolTimeout

import app as app_module
from bootstrap_runtime import bootstrap
from rate_limits import DatabaseRateLimits
from runtime_store import RuntimeStore, open_pool
from verify_runtime_restore import fresh_database

PASSWORD = "ci-runtime-disposable-only-20261113"


@pytest.fixture
def pooled_store():
    opened = []
    with fresh_database(os.environ["TEST_DATABASE_URL"], closed=False) as url:
        bootstrap(url, PASSWORD)
        runtime_url = make_conninfo(url, user="meter_api_runtime", password=PASSWORD)

        def make(size, timeout=5.0):
            pool = open_pool(runtime_url, size, timeout=timeout)
            opened.append(pool)
            return RuntimeStore(runtime_url, pool=pool), pool

        try:
            yield make
        finally:
            # Close before the disposable database is dropped.
            for pool in opened:
                pool.close()


def test_pool_reuses_connections_across_request_calls(pooled_store):
    store, pool = pooled_store(2)
    tenant, token = store.scoped().create_tenant()
    for _ in range(25):
        assert store.authenticate(token)["id"] == tenant["id"]
        assert store.admit(token, "peer")
        with store.scoped(token).tenant(tenant["id"]):
            pass
    # 75 request-path calls, served by at most two physical connections.
    assert pool.get_stats()["connections_num"] <= 2


def test_tenant_scope_and_locks_do_not_leak_to_the_next_borrower(pooled_store):
    store, _ = pooled_store(1)
    tenant, token = store.scoped().create_tenant()
    with store.scoped(token).tenant(tenant["id"]) as conn:
        first_pid = conn.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]
        assert conn.execute("SELECT meter_api.current_tenant() AS id").fetchone()["id"] == tenant["id"]
    with store.connection() as conn:
        row = conn.execute(
            "SELECT pg_backend_pid() AS pid, current_setting('app.bearer_token', true) AS bearer,"
            " meter_api.current_tenant() AS tenant, current_setting('statement_timeout') AS budget,"
            " (SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND pid=pg_backend_pid()) AS locks"
        ).fetchone()
    assert row["pid"] == first_pid  # same physical session, borrowed again
    assert not row["bearer"] and row["tenant"] is None
    assert row["budget"] == "5s" and row["locks"] == 0


def test_failed_transaction_is_rolled_back_before_reuse(pooled_store):
    store, _ = pooled_store(1)
    with pytest.raises(psycopg.errors.DivisionByZero):
        with store.connection() as conn:
            conn.execute("SELECT 1/0")
    with store.connection() as conn:
        assert conn.execute("SELECT 1 AS ok").fetchone()["ok"] == 1


def test_exhausted_pool_fails_admission_closed(pooled_store):
    store, pool = pooled_store(1, timeout=0.2)
    assert issubclass(PoolTimeout, psycopg.OperationalError)
    held, release = threading.Event(), threading.Event()

    def hold():
        with pool.connection():
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert held.wait(5)
        assert DatabaseRateLimits(lambda: store).admit("anonymous", "peer") is None
    finally:
        release.set()
        holder.join()
    assert DatabaseRateLimits(lambda: store).admit("anonymous", "peer") is True


@pytest.mark.parametrize("value", ["-1", "65"])
def test_app_rejects_out_of_range_pool_size(monkeypatch, value):
    for name in ("ADMIN_DATABASE_URL", "DATABASE_URL", "TEST_DATABASE_URL", "METER_RUNTIME_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("METER_RUNTIME_DATABASE_URL", "postgresql://unused@127.0.0.1:1/none")
    monkeypatch.setenv("METER_DB_POOL_SIZE", value)

    async def start():
        async with app_module.lifespan(app_module.app):
            pass

    with pytest.raises(ValueError, match="METER_DB_POOL_SIZE"):
        asyncio.run(start())
