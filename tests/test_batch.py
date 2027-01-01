"""POST /api/usage/batch: up to 100 usage events in one transaction, all stored or none.

The store rules are checked on both logins: the administrative Store and the restricted runtime login the
HTTP process uses, which counts duplicates through a reviewed definer function instead of a table update.
"""

import json
import os

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

import app
from bootstrap_runtime import bootstrap
from demo import usage
from runtime_store import RuntimeStore
from store import BATCH_LIMIT, Capacity, Conflict, Store
from verify_batch import ACCOUNT_REQUEST_LIMIT, EVENT_CAP, SIZES, events_per_account, plan

RUNTIME_PASSWORD = "ci-runtime-disposable-only-20261113"


@pytest.fixture(scope="module")
def admin():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.fail("TEST_DATABASE_URL is required: integration tests must run against PostgreSQL")
    with psycopg.connect(url) as conn:
        if not conn.execute("SELECT current_database()").fetchone()[0].endswith("_test"):
            pytest.fail("Integration database must end in _test; refusing to mutate it")
    return Store(url)


@pytest.fixture(scope="module")
def runtime(admin):
    bootstrap(admin.admin_url, RUNTIME_PASSWORD)
    return RuntimeStore(make_conninfo(admin.admin_url, user="meter_api_runtime", password=RUNTIME_PASSWORD))


@pytest.fixture(params=["admin", "runtime"])
def login(request, admin, runtime):
    """The store for one account: the admin Store, or the runtime login scoped to that account's token."""
    return (lambda _token: admin) if request.param == "admin" else runtime.scoped


@pytest.fixture
def account(admin):
    created = []

    def make():
        tenant, token = admin.create_tenant()
        created.append(tenant["id"])
        return tenant["id"], token

    yield make
    with admin.admin() as conn:
        for tenant_id in created:
            conn.execute("DELETE FROM tenants WHERE id=%s", (tenant_id,))


def stored(admin, tenant_id):
    return sorted((e["id"], e["units"], e["correction_of"]) for e in admin.snapshot(tenant_id)[0])


def duplicate_count(admin, tenant_id):
    return admin.describe(tenant_id)["duplicate_events"]


def events(prefix, count, units=10):
    return [usage(f"{prefix}-{i:03d}", units) for i in range(count)]


def test_batch_stores_every_event_and_a_replay_changes_nothing(admin, login, account):
    tenant_id, token = account()
    backend = login(token)
    batch = events("b", 3)
    first = backend.ingest_usage_batch(tenant_id, batch)
    assert first == {
        "events": 3,
        "accepted": 3,
        "duplicates": 0,
        "results": [
            {"source": "demo-api", "id": f"b-{i:03d}", "accepted": True, "duplicate": False} for i in range(3)
        ],
    }
    before = stored(admin, tenant_id)
    again = backend.ingest_usage_batch(tenant_id, batch)
    assert (again["accepted"], again["duplicates"]) == (0, 3)
    assert all(r["duplicate"] for r in again["results"])
    assert stored(admin, tenant_id) == before
    assert duplicate_count(admin, tenant_id) == 3


def test_an_event_repeated_inside_one_batch_is_stored_once(admin, login, account):
    tenant_id, token = account()
    backend = login(token)
    result = backend.ingest_usage_batch(tenant_id, [usage("same", 5), usage("other", 7), usage("same", 5)])
    assert [r["duplicate"] for r in result["results"]] == [False, False, True]
    assert stored(admin, tenant_id) == [("other", 7, None), ("same", 5, None)]
    assert duplicate_count(admin, tenant_id) == 1


def test_a_batch_and_single_events_share_one_ledger(admin, login, account):
    tenant_id, token = account()
    backend = login(token)
    backend.ingest_usage(tenant_id, usage("single", 4))
    result = backend.ingest_usage_batch(tenant_id, [usage("single", 4), usage("batched", 6)])
    assert [r["accepted"] for r in result["results"]] == [False, True]
    assert backend.ingest_usage(tenant_id, usage("batched", 6))["duplicate"] is True
    assert stored(admin, tenant_id) == [("batched", 6, None), ("single", 4, None)]


@pytest.mark.parametrize(
    ("bad", "error", "message"),
    [
        (usage("negative", -5), ValueError, "events[2]: Negative usage requires correction_of"),
        (usage("kept", 11), Conflict, "events[2]: Event identity reused with different content"),
        (usage("orphan", -1, correction_of="missing"), ValueError, "events[2]: Correction requires"),
        (dict(usage("zero", 1), units=0), ValueError, "events[2]: Units must be a non-zero integer"),
    ],
)
def test_one_bad_event_stores_nothing_and_is_named_by_position(admin, login, account, bad, error, message):
    tenant_id, token = account()
    backend = login(token)
    backend.ingest_usage(tenant_id, usage("kept", 10))
    with pytest.raises(error) as raised:
        backend.ingest_usage_batch(tenant_id, [usage("a", 1), usage("b", 2), bad, usage("c", 3)])
    assert str(raised.value).startswith(message)
    assert type(raised.value) is error
    assert stored(admin, tenant_id) == [("kept", 10, None)]
    # Nothing was half-written, so the corrected batch goes through as is.
    fixed = [usage("a", 1), usage("b", 2), usage("c", 3)]
    assert backend.ingest_usage_batch(tenant_id, fixed)["accepted"] == 3


def test_a_correction_may_follow_its_original_in_the_same_batch(admin, login, account):
    tenant_id, token = account()
    backend = login(token)
    result = backend.ingest_usage_batch(
        tenant_id, [usage("order", 100), usage("refund", -30, correction_of="order")]
    )
    assert result["accepted"] == 2
    assert stored(admin, tenant_id) == [("order", 100, None), ("refund", -30, "order")]
    with pytest.raises(ValueError, match=r"^events\[1\]: Correction would create negative usage"):
        backend.ingest_usage_batch(tenant_id, [usage("x", 1), usage("too-much", -71, correction_of="order")])
    assert len(stored(admin, tenant_id)) == 2


def test_a_correction_before_its_original_is_refused(admin, login, account):
    tenant_id, token = account()
    backend = login(token)
    with pytest.raises(ValueError, match=r"^events\[0\]: Correction requires an existing original"):
        backend.ingest_usage_batch(
            tenant_id, [usage("refund", -30, correction_of="order"), usage("order", 100)]
        )
    assert stored(admin, tenant_id) == []


def test_the_500_event_cap_counts_every_event_in_the_batch(admin, login, account):
    tenant_id, token = account()
    backend = login(token)
    for block in range(4):
        assert backend.ingest_usage_batch(tenant_id, events(f"k{block}", 100))["accepted"] == 100
    backend.ingest_usage_batch(tenant_id, events("k4", 50))
    with pytest.raises(Capacity, match=r"^events\[50\]: Sandbox usage limit: 500 unique events"):
        backend.ingest_usage_batch(tenant_id, events("over", 51))
    assert len(stored(admin, tenant_id)) == 450
    assert backend.ingest_usage_batch(tenant_id, events("over", 50))["accepted"] == 50
    # A replay at the cap is still a duplicate, as it is for single events.
    assert backend.ingest_usage_batch(tenant_id, events("over", 50))["duplicates"] == 50
    with pytest.raises(Capacity):
        backend.ingest_usage_batch(tenant_id, [usage("one-more", 1)])
    assert len(stored(admin, tenant_id)) == 500


@pytest.mark.parametrize("size", [0, BATCH_LIMIT + 1])
def test_a_batch_holds_1_to_100_events(login, account, size):
    tenant_id, token = account()
    backend = login(token)
    with pytest.raises(ValueError, match="A batch holds 1 to 100 events"):
        backend.ingest_usage_batch(tenant_id, events("s", size))


def test_accounts_do_not_see_each_others_batches(admin, runtime, account):
    first, first_token = account()
    second, second_token = account()
    runtime.scoped(first_token).ingest_usage_batch(first, [usage("shared-id", 10)])
    # The same identity in another account is a new event there, not a conflict.
    assert runtime.scoped(second_token).ingest_usage_batch(second, [usage("shared-id", 99)])["accepted"] == 1
    # One account's token cannot write a batch into another account.
    with pytest.raises(ValueError, match="Account scope is unavailable"):
        runtime.scoped(first_token).ingest_usage_batch(second, [usage("intruder", 1)])
    assert stored(admin, first) == [("shared-id", 10, None)]
    assert stored(admin, second) == [("shared-id", 99, None)]


# --- HTTP ------------------------------------------------------------------------------------------------


@pytest.fixture
def client(runtime, monkeypatch):
    from rate_limits import RateLimits

    monkeypatch.setattr(app, "store", runtime)
    monkeypatch.setattr(app, "limits", RateLimits())
    return TestClient(app.app)


def post(client, token, body, path="/api/usage/batch"):
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return client.post(
        path,
        content=content,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )


def test_http_batch_of_100(admin, client, account):
    tenant_id, token = account()
    response = post(client, token, {"events": events("h", 100)})
    assert response.status_code == 200
    assert (response.json()["accepted"], response.json()["duplicates"]) == (100, 0)
    replay = post(client, token, {"events": events("h", 100)})
    assert (replay.json()["accepted"], replay.json()["duplicates"]) == (0, 100)
    assert len(stored(admin, tenant_id)) == 100


def test_http_longest_valid_batch_fits_the_64kb_limit(admin, client, account):
    tenant_id, token = account()
    source = "s" * 64
    originals = [dict(usage(f"{'o' * 90}{i:06d}", 100000), source=source) for i in range(50)]
    corrections = [
        dict(
            usage(f"{'c' * 90}{i:06d}", -100000, correction_of=original["id"]),
            source=source,
            occurred_at="2026-10-03T12:00:00.000001+00:00",
        )
        for i, original in enumerate(originals)
    ]
    for original in originals:
        original["occurred_at"] = "2026-10-03T12:00:00.000001+00:00"
    body = json.dumps({"events": originals + corrections}, indent=1).encode()
    assert 32 * 1024 < len(body) <= 64 * 1024
    response = post(client, token, body)
    assert response.status_code == 200, response.text
    assert response.json()["accepted"] == 100
    assert len(stored(admin, tenant_id)) == 100


def test_http_body_limits_are_64kb_for_batches_and_8kb_elsewhere(client, account):
    _, token = account()
    batch = post(client, token, b" " * (64 * 1024) + b"{}")
    assert (batch.status_code, batch.json()) == (413, {"detail": "Request exceeds 64KB"})
    chunked = client.post(
        "/api/usage/batch",
        content=(b" " * 4096 for _ in range(17)),
        headers={"Authorization": f"Bearer {token}"},
    )
    assert (chunked.status_code, chunked.json()) == (413, {"detail": "Request exceeds 64KB"})
    single = post(client, token, b" " * 8192 + b"{}", path="/api/usage")
    assert (single.status_code, single.json()) == (413, {"detail": "Request exceeds 8KB"})


@pytest.mark.parametrize("size", [0, 101])
def test_http_refuses_empty_and_oversized_batches(client, account, size):
    _, token = account()
    assert post(client, token, {"events": events("n", size, units=1)}).status_code == 422


def test_http_errors_map_to_the_single_event_statuses(admin, client, account):
    tenant_id, token = account()
    post(client, token, {"events": [usage("first", 10)]})
    conflict = post(client, token, {"events": [usage("fresh", 1), usage("first", 11)]})
    assert conflict.status_code == 409
    assert conflict.json() == {"detail": "events[1]: Event identity reused with different content"}
    rule = post(client, token, {"events": [usage("fresh", 1), usage("fresh-2", -1)]})
    assert rule.status_code == 422
    assert rule.json() == {"detail": "events[1]: Negative usage requires correction_of"}
    assert stored(admin, tenant_id) == [("first", 10, None)]
    assert post(client, "not-a-token", {"events": [usage("x", 1)]}).status_code == 401


def test_http_schema_errors_name_the_event(client, account):
    _, token = account()
    bad = dict(usage("typo", 1), unit=1)
    response = post(client, token, {"events": [usage("fine", 1), bad]})
    assert response.status_code == 422
    assert any(issue["loc"][:3] == ["body", "events", 1] for issue in response.json()["detail"])


# --- The throughput harness ------------------------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
def test_the_measurement_plan_stays_inside_every_account_limit(size):
    tokens = [f"token-{n}" for n in range(64)]
    requests = plan(size, tokens)
    per_account = {token: 0 for token in tokens}
    for _, token, chunk in requests:
        per_account[token] += 1
        assert len(chunk) == size
    # Two passes plus the warm-up must fit one minute's allowance; the events must fit the sandbox cap.
    assert 2 * max(per_account.values()) + 1 <= ACCOUNT_REQUEST_LIMIT
    assert events_per_account(size) <= EVENT_CAP
    ids = [event["id"] for _, _, chunk in requests for event in chunk]
    assert len(ids) == len(set(ids)) == 64 * events_per_account(size)
