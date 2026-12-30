"""Webhook outbox, dispatcher and inbox against PostgreSQL, through the restricted runtime and dispatcher logins."""

import asyncio
import os
import threading
import time
from datetime import datetime
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from standardwebhooks.webhooks import Webhook

import app as app_module
import webhooks
from bootstrap_runtime import bootstrap
from demo import usage
from runtime_store import RuntimeStore
from store import Capacity
from verify_runtime_restore import fresh_database

RUNTIME_PASSWORD = "ci-runtime-disposable-only-20261113"
DISPATCH_PASSWORD = "ci-dispatch-disposable-only-20261229"
PUBLIC_URL = "https://meterwork.example"
FAST = {"schedule": (0,) * 7, "jitter": 0.0}


@pytest.fixture(scope="module")
def env():
    with fresh_database(os.environ["TEST_DATABASE_URL"], closed=False) as admin_url:
        bootstrap(admin_url, RUNTIME_PASSWORD, DISPATCH_PASSWORD)
        runtime_url = make_conninfo(admin_url, user="meter_api_runtime", password=RUNTIME_PASSWORD)
        dispatch_url = make_conninfo(admin_url, user="meter_dispatch", password=DISPATCH_PASSWORD)
        yield SimpleNamespace(
            admin=admin_url, runtime=runtime_url, dispatch=dispatch_url, store=RuntimeStore(runtime_url)
        )
        with psycopg.connect(admin_url) as conn:
            conn.execute("DELETE FROM tenants WHERE scope='disposable-sandbox'")


@pytest.fixture(autouse=True)
def empty_outbox(env):
    # The dispatcher serves every account in the database, so start each test with nothing queued.
    with psycopg.connect(env.admin) as conn:
        conn.execute("DELETE FROM webhook_outbox")


def account(env):
    tenant, token = env.store.scoped().create_tenant()
    return tenant["id"], env.store.scoped(token)


def admin_rows(env, query, *args):
    with psycopg.connect(env.admin, row_factory=dict_row) as conn:
        return conn.execute(query, args).fetchall()


class Recorder:
    def __init__(self, *statuses, delay=0.0):
        self.statuses = list(statuses) or [204]
        self.sent = []
        self.delay = delay
        self.lock = threading.Lock()

    def __call__(self, url, headers, body):
        time.sleep(self.delay)
        with self.lock:
            self.sent.append((url, headers, body))
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if isinstance(status, BaseException):
            raise status
        return status


def dispatcher(env, send, **options):
    return webhooks.Dispatcher(env.dispatch, send=send, **{**FAST, **options})


def drain(env, send, **options):
    worker = dispatcher(env, send, **options)
    while worker.run_once():
        pass
    return worker


def test_statement_and_its_notification_commit_together(env):
    tenant_id, runtime = account(env)
    runtime.publish(tenant_id, "2026-09")  # no endpoints yet: nothing to notify
    assert admin_rows(env, "SELECT * FROM webhook_outbox WHERE tenant_id=%s", tenant_id) == []
    runtime.create_endpoint(tenant_id, url="https://hooks.example.com/a")
    runtime.ingest_usage(tenant_id, usage("first", 100))
    first = runtime.publish(tenant_id, "2026-10")
    same = admin_rows(
        env,
        "SELECT s.xmin::text = o.xmin::text AS same_txn, o.event_type, o.payload FROM statements s "
        "JOIN webhook_outbox o ON o.tenant_id=s.tenant_id AND o.payload->'data'->>'statement_id'=s.id "
        "WHERE s.tenant_id=%s",
        tenant_id,
    )
    assert len(same) == 1 and same[0]["same_txn"] and same[0]["event_type"] == "statement.published"
    assert same[0]["payload"]["data"]["content_sha256"] == first["content_sha256"]
    assert runtime.publish(tenant_id, "2026-10")["id"] == first["id"]  # unchanged: no new event
    assert len(admin_rows(env, "SELECT 1 FROM webhook_outbox WHERE tenant_id=%s", tenant_id)) == 1
    runtime.ingest_usage(tenant_id, usage("late", 40))
    revised = runtime.publish(tenant_id, "2026-10")
    data = admin_rows(
        env,
        "SELECT payload->'data' AS d FROM webhook_outbox WHERE tenant_id=%s AND event_type='statement.revised'",
        tenant_id,
    )[0]["d"]
    assert data["revision"] == 2 and data["previous_revision"] == 1
    assert data["change_microusd"] == revised["amount_microusd"] - first["amount_microusd"] != 0


def test_failed_publication_leaves_neither_statement_nor_notification(env):
    tenant_id, runtime = account(env)
    runtime.create_endpoint(tenant_id, url="https://hooks.example.com/a")
    runtime.ingest_usage(tenant_id, usage("first", 100))

    def fail(conn, result):
        raise RuntimeError("simulated failure after the outbox insert")

    with pytest.raises(RuntimeError):
        runtime.publish(tenant_id, "2026-10", before_commit=fail)
    assert admin_rows(env, "SELECT 1 FROM statements WHERE tenant_id=%s", tenant_id) == []
    assert admin_rows(env, "SELECT 1 FROM webhook_outbox WHERE tenant_id=%s", tenant_id) == []


def test_accounts_cannot_see_or_touch_each_others_webhooks(env):
    a, runtime_a = account(env)
    b, runtime_b = account(env)
    endpoint = runtime_a.create_endpoint(a, inbox=True, public_url=PUBLIC_URL)
    event = runtime_a.enqueue_test(a, endpoint["id"])["event_id"]
    assert runtime_b.list_endpoints(b) == [] and runtime_b.deliveries(b) == []
    for call in (
        lambda: runtime_b.enqueue_test(b, endpoint["id"]),
        lambda: runtime_b.inbox(b, endpoint["id"]),
        lambda: runtime_b.redeliver(b, event, endpoint["id"]),
    ):
        with pytest.raises(LookupError):
            call()
    with runtime_b.tenant(b) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO webhook_outbox(tenant_id,event_id,endpoint_id,event_type,payload) "
                "VALUES(%s,%s,%s,'webhook.test','{}')",
                (a, webhooks.new_message_id(), endpoint["id"]),
            )
    for statement in (
        "UPDATE webhook_outbox SET status='delivered'",
        "DELETE FROM webhook_endpoints",
        "SELECT * FROM meter_api.claim_deliveries(1,30)",
        "INSERT INTO webhook_attempts VALUES('x','x','x',1,now(),0,200,null,'delivered')",
    ):
        with runtime_a.tenant(a) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)


def test_endpoint_rules(env):
    tenant_id, runtime = account(env)
    with pytest.raises(webhooks.UnsafeDestination):
        runtime.create_endpoint(tenant_id, url="https://169.254.169.254/latest")
    with pytest.raises(ValueError, match="not configured"):
        runtime.create_endpoint(tenant_id, inbox=True, public_url=None)
    created = [runtime.create_endpoint(tenant_id, url=f"https://hooks.example.com/{n}") for n in range(3)]
    assert all(item["secret"].startswith("whsec_") for item in created)
    # A full sandbox is a capacity limit (429), like its event limits, not an invalid request (422).
    with pytest.raises(Capacity, match="at most 3"):
        runtime.create_endpoint(tenant_id, url="https://hooks.example.com/4")
    listed = runtime.list_endpoints(tenant_id)
    assert [row["id"] for row in listed] == [item["id"] for item in created]
    assert all("secret" not in row and row["secret_hint"].endswith("...") for row in listed)


def test_signed_delivery_is_recorded(env):
    tenant_id, runtime = account(env)
    endpoint = runtime.create_endpoint(tenant_id, url="https://hooks.example.com/ok")
    event = runtime.enqueue_test(tenant_id, endpoint["id"])["event_id"]
    send = Recorder(200)
    worker = drain(env, send)
    assert worker.stats["delivered"] == 1 and len(send.sent) == 1
    url, headers, body = send.sent[0]
    assert url == "https://hooks.example.com/ok" and headers["webhook-id"] == event
    assert Webhook(endpoint["secret"]).verify(body, headers)["type"] == "webhook.test"
    row = runtime.deliveries(tenant_id)[0]
    assert row["status"] == "delivered" and row["attempts"] == 1 and row["last_status"] == 200
    assert [a["outcome"] for a in row["attempt_log"]] == ["delivered"]


def test_retries_dead_letter_and_manual_redelivery_keep_the_message_id(env):
    tenant_id, runtime = account(env)
    endpoint = runtime.create_endpoint(tenant_id, url="https://hooks.example.com/flaky")
    event = runtime.enqueue_test(tenant_id, endpoint["id"])["event_id"]
    failing = Recorder(500, ConnectionRefusedError(), 302, 500)
    for _ in range(webhooks.MAX_ATTEMPTS + 2):
        dispatcher(env, failing).run_once()
    row = runtime.deliveries(tenant_id)[0]
    assert row["status"] == "dead" and row["attempts"] == webhooks.MAX_ATTEMPTS == len(failing.sent)
    outcomes = [a["outcome"] for a in row["attempt_log"]]
    assert outcomes == ["retry"] * 7 + ["dead"]
    errors = [a["error"] for a in row["attempt_log"][:3]]
    assert errors == ["HTTP 500", "connection refused", "HTTP 302: redirects are not followed"]
    with pytest.raises(LookupError):
        runtime.redeliver(tenant_id, event, webhooks.new_endpoint_id())  # unknown pair
    assert runtime.redeliver(tenant_id, event, endpoint["id"])["status"] == "pending"
    with pytest.raises(ValueError, match="Only delivered or dead-lettered"):
        runtime.redeliver(tenant_id, event, endpoint["id"])  # already pending
    healthy = Recorder(204)
    drain(env, healthy)
    row = runtime.deliveries(tenant_id)[0]
    assert row["status"] == "delivered" and row["attempts"] == 9 and row["attempt_limit"] == 16
    assert {h["webhook-id"] for _, h, _ in failing.sent + healthy.sent} == {event}


def test_retry_waits_for_its_backoff(env):
    tenant_id, runtime = account(env)
    endpoint = runtime.create_endpoint(tenant_id, url="https://hooks.example.com/slow")
    runtime.enqueue_test(tenant_id, endpoint["id"])
    send = Recorder(503)
    dispatcher(env, send, schedule=(60,) * 7).run_once()
    assert dispatcher(env, send).run_once() == 0  # not due for about a minute
    row = runtime.deliveries(tenant_id)[0]
    wait = (
        row["next_attempt_at"] - datetime.fromisoformat(row["attempt_log"][0]["started_at"])
    ).total_seconds()
    assert 45 <= wait <= 75


def test_concurrent_dispatchers_send_each_message_once(env):
    tenant_id, runtime = account(env)
    endpoints = [runtime.create_endpoint(tenant_id, url=f"https://hooks.example.com/{n}") for n in range(3)]
    for _ in range(10):
        for endpoint in endpoints:
            runtime.enqueue_test(tenant_id, endpoint["id"])
    send = Recorder(204, delay=0.01)
    workers = [dispatcher(env, send, batch=3) for _ in range(4)]

    def work(worker):
        while worker.run_once():
            pass

    threads = [threading.Thread(target=work, args=(w,)) for w in workers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    pairs = [(h["webhook-id"], url) for url, h, _ in send.sent]
    assert len(pairs) == 30 == len(set(pairs))
    assert sum(w.stats["claimed"] for w in workers) == 30
    assert sum(1 for w in workers if w.stats["claimed"]) >= 2  # the work really was shared


def test_expired_lease_is_sent_again_with_the_same_id_and_the_late_result_is_discarded(env):
    tenant_id, runtime = account(env)
    endpoint = runtime.create_endpoint(tenant_id, url="https://hooks.example.com/crash")
    event = runtime.enqueue_test(tenant_id, endpoint["id"])["event_id"]
    send = Recorder(204)
    rescuer = dispatcher(env, send)

    def stall(row, status):
        time.sleep(1.3)  # the first worker hangs after sending; its lease runs out
        assert rescuer.run_once() == 1

    slow = dispatcher(env, send, lease_seconds=1, after_send=stall)
    slow.run_once()
    assert slow.stats["lost_lease"] == 1 and rescuer.stats["delivered"] == 1
    row = runtime.deliveries(tenant_id)[0]
    assert row["status"] == "delivered" and row["attempts"] == 2
    log = row["attempt_log"]
    assert [a["outcome"] for a in log] == ["retry", "delivered"] and "lease expired" in log[0]["error"]
    assert [h["webhook-id"] for _, h, _ in send.sent] == [event, event]


def test_expired_lease_on_the_final_attempt_dead_letters(env):
    tenant_id, runtime = account(env)
    endpoint = runtime.create_endpoint(tenant_id, url="https://hooks.example.com/last")
    event = runtime.enqueue_test(tenant_id, endpoint["id"])["event_id"]
    with psycopg.connect(env.admin) as conn:
        conn.execute("UPDATE webhook_outbox SET attempt_limit=1 WHERE event_id=%s", (event,))
    rescuer = dispatcher(env, Recorder(204))

    def stall(row, status):
        time.sleep(1.3)
        assert rescuer.run_once() == 0

    slow = dispatcher(env, Recorder(204), lease_seconds=1, after_send=stall)
    slow.run_once()
    row = runtime.deliveries(tenant_id)[0]
    assert slow.stats["lost_lease"] == 1
    assert row["status"] == "dead" and "final attempt" in row["last_error"]
    assert runtime.redeliver(tenant_id, event, endpoint["id"])["status"] == "pending"


def test_a_stale_lease_cannot_record_a_result_while_a_newer_lease_is_open(env):
    tenant_id, runtime = account(env)
    endpoint = runtime.create_endpoint(tenant_id, url="https://hooks.example.com/stale")
    runtime.enqueue_test(tenant_id, endpoint["id"])
    finish = "SELECT meter_api.finish_delivery(%s,%s,%s,%s,now(),5,%s,NULL,0) AS outcome"
    with psycopg.connect(env.dispatch, row_factory=dict_row, autocommit=True) as conn:
        first = conn.execute("SELECT * FROM meter_api.claim_deliveries(1,1)").fetchone()
        time.sleep(1.2)
        second = conn.execute("SELECT * FROM meter_api.claim_deliveries(1,30)").fetchone()
        assert second["event_id"] == first["event_id"] and second["attempt"] == 2
        keys = (first["tenant_id"], first["event_id"], first["endpoint_id"])
        assert conn.execute(finish, (*keys, first["lease_token"], 204)).fetchone()["outcome"] is None
        assert conn.execute(finish, (*keys, second["lease_token"], 204)).fetchone()["outcome"] == "delivered"
    assert [a["outcome"] for a in runtime.deliveries(tenant_id)[0]["attempt_log"]] == ["retry", "delivered"]


def test_demo_read_mode_never_exposes_webhook_rows(env):
    with psycopg.connect(env.admin) as conn:
        conn.execute(
            "INSERT INTO webhook_endpoints(tenant_id,id,url,secret) VALUES('demo',%s,'https://hooks.example.com/d',%s)",
            (webhooks.new_endpoint_id(), webhooks.new_secret()),
        )
    try:
        with env.store.scoped(demo=True).tenant("demo") as conn:
            assert (
                conn.execute("SELECT count(*) AS n FROM statements").fetchone()["n"] > 0
            )  # demo data is readable
            assert conn.execute("SELECT count(*) AS n FROM webhook_endpoints").fetchone()["n"] == 0
    finally:
        with psycopg.connect(env.admin) as conn:
            conn.execute("DELETE FROM webhook_endpoints WHERE tenant_id='demo'")


def test_dispatcher_login_is_verified_and_cannot_read_tables(env):
    worker = dispatcher(env, Recorder(204))
    worker.connect().close()  # passes the privilege check
    with psycopg.connect(env.dispatch) as conn:
        for table in ("webhook_endpoints", "webhook_outbox", "tenants", "statements"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(f"SELECT 1 FROM public.{table} LIMIT 1")
            conn.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT meter_api.redeliver('a','b')")
    with pytest.raises(ValueError, match="meter_dispatch"):
        webhooks.Dispatcher(env.runtime).connect()
    with psycopg.connect(env.admin) as conn:
        conn.execute("GRANT SELECT ON public.tenants TO meter_dispatch")
    try:
        with pytest.raises(ValueError, match="direct table access"):
            webhooks.Dispatcher(env.dispatch).connect()
    finally:
        with psycopg.connect(env.admin) as conn:
            conn.execute("REVOKE SELECT ON public.tenants FROM meter_dispatch")


def test_inbox_stores_bounded_messages_and_checks_signatures(env):
    tenant_id, runtime = account(env)
    inbox = runtime.create_endpoint(tenant_id, inbox=True, public_url=PUBLIC_URL)
    plain = runtime.create_endpoint(tenant_id, url="https://hooks.example.com/plain")
    assert inbox["url"] == f"{PUBLIC_URL}/api/hooks/inbox/{inbox['id']}"
    runtime.enqueue_test(tenant_id, inbox["id"])

    def to_inbox(url, headers, body):
        endpoint_id = url.rsplit("/", 1)[1]
        return 204 if env.store.inbox_receive(endpoint_id, headers, body.decode()) else 404

    drain(env, to_inbox)
    forged = webhooks.headers_for(webhooks.new_secret(), "msg_forged", b'{"type":"webhook.test"}')
    assert env.store.inbox_receive(inbox["id"], forged, '{"type":"webhook.test"}')
    assert not env.store.inbox_receive(plain["id"], forged, "{}")  # not an inbox
    assert not env.store.inbox_receive(webhooks.new_endpoint_id(), forged, "{}")
    with pytest.raises(ValueError):
        env.store.inbox_receive(inbox["id"], {"webhook-id": "x" * 129}, "{}")
    seen = runtime.inbox(tenant_id, inbox["id"])
    assert [m["signature_valid"] for m in seen] == [False, True]
    assert "No signature matches" in seen[0]["rejection"] and seen[1]["body"]["type"] == "webhook.test"
    with pytest.raises(LookupError):
        runtime.inbox(tenant_id, plain["id"])
    for n in range(55):
        env.store.inbox_receive(inbox["id"], {"webhook-id": f"msg_{n}"}, "{}")
    kept = admin_rows(
        env, "SELECT webhook_id FROM webhook_inbox WHERE endpoint_id=%s ORDER BY id", inbox["id"]
    )
    assert len(kept) == 50 and kept[-1]["webhook_id"] == "msg_54"


def test_http_routes(env, monkeypatch):
    monkeypatch.setattr(app_module, "store", env.store)
    monkeypatch.setenv("METER_PUBLIC_URL", PUBLIC_URL)
    client = TestClient(app_module.app)
    token = client.post("/api/sandbox").json()["token"]
    auth = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/webhooks").status_code == 401
    assert client.post("/api/webhooks", json={"url": "http://example.com/x"}, headers=auth).status_code == 422
    assert client.post("/api/webhooks", json={"inbox": "yes"}, headers=auth).status_code == 422
    created = client.post("/api/webhooks", json={"inbox": True}, headers=auth)
    assert created.status_code == 201
    endpoint = created.json()
    assert client.get("/api/webhooks", headers=auth).json()[0]["id"] == endpoint["id"]
    assert client.post(f"/api/webhooks/{endpoint['id']}/test", headers=auth).status_code == 202
    assert client.post("/api/webhooks/we_nothex/test", headers=auth).status_code == 422
    assert client.post(f"/api/webhooks/{webhooks.new_endpoint_id()}/test", headers=auth).status_code == 404
    delivery = client.get("/api/webhooks/deliveries", headers=auth).json()[0]
    assert delivery["status"] == "pending" and delivery["event_type"] == "webhook.test"
    redeliver = f"/api/webhooks/deliveries/{delivery['event_id']}/{endpoint['id']}/redeliver"
    assert client.post(redeliver, headers=auth).status_code == 422  # still pending
    body = webhooks.encode_body({"type": "webhook.test", "data": {}})
    signed = webhooks.headers_for(endpoint["secret"], "msg_http", body)
    hook = f"/api/hooks/inbox/{endpoint['id']}"
    assert client.post(hook, content=body, headers=signed).status_code == 204
    assert client.post(f"/api/hooks/inbox/{webhooks.new_endpoint_id()}", content=body).status_code == 404
    assert client.post(hook, content=b"not json").status_code == 422
    assert client.post(hook, content=b"{" + b" " * 9000 + b"}").status_code == 413
    seen = client.get(f"/api/webhooks/{endpoint['id']}/inbox", headers=auth).json()
    assert seen[0]["webhook_id"] == "msg_http" and seen[0]["signature_valid"] is True
    assert client.get("/internal/webhooks").json() == {"enabled": False}


def test_lifespan_starts_only_a_verified_dispatcher(env, monkeypatch):
    for name in ("ADMIN_DATABASE_URL", "DATABASE_URL", "TEST_DATABASE_URL", "METER_RUNTIME_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("METER_RUNTIME_DATABASE_URL", env.runtime)
    monkeypatch.setenv("METER_DISPATCH_DATABASE_URL", env.runtime)  # wrong login on purpose

    async def start():
        async with app_module.lifespan(app_module.app):
            return dict(app_module.dispatcher.stats)

    with pytest.raises(ValueError, match="meter_dispatch"):
        asyncio.run(start())
    monkeypatch.setenv("METER_DISPATCH_DATABASE_URL", env.dispatch)
    assert asyncio.run(start())["errors"] == 0
    assert app_module.dispatcher is None  # stopped on shutdown
