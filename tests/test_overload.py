import asyncio

import httpx
import pytest

import app as app_module
from overload import Admission, InFlightLimit, parse_limit


class Held:
    """Inner ASGI app that records each call and blocks until released."""

    def __init__(self, fail=False):
        self.calls = []
        self.release = asyncio.Event()
        self.fail = fail

    async def __call__(self, scope, receive, send):
        self.calls.append(scope["path"])
        await self.release.wait()
        if self.fail:
            raise RuntimeError("handler failed")
        await send(
            {"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]}
        )
        await send({"type": "http.response.body", "body": b"ok"})


def run(coroutine):
    return asyncio.run(coroutine)


async def until(condition):
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not reached")


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def test_requests_over_the_cap_are_turned_away_before_the_handler_runs():
    async def scenario():
        inner, gate = Held(), Admission(limit=2)
        async with client(
            InFlightLimit(inner, gate, headers=[("X-Content-Type-Options", "nosniff")])
        ) as http:
            first = asyncio.create_task(http.post("/api/usage", json={"id": "a"}))
            second = asyncio.create_task(http.post("/api/usage", json={"id": "b"}))
            await until(lambda: gate.in_flight == 2)
            # A bounded wait: a broken gate would queue this request behind the held ones.
            busy = await asyncio.wait_for(http.post("/api/usage", json={"id": "c"}), 2)
            assert busy.status_code == 503
            assert busy.headers["retry-after"] == "1"
            assert busy.headers["cache-control"] == "no-store"
            assert busy.headers["x-content-type-options"] == "nosniff"
            assert busy.json()["outcome"] == "not_accepted"
            # The shed request never reached the handler, so it cannot have side effects.
            assert inner.calls == ["/api/usage", "/api/usage"]
            assert gate.shed == 1
            inner.release.set()
            assert [r.status_code for r in await asyncio.gather(first, second)] == [200, 200]
            assert gate.in_flight == 0
            # Capacity is released: the retry is served.
            assert (await http.post("/api/usage", json={"id": "c"})).status_code == 200
            assert inner.calls[-1] == "/api/usage" and len(inner.calls) == 3

    run(scenario())


def test_slot_is_released_when_the_handler_raises():
    async def scenario():
        inner, gate = Held(fail=True), Admission(limit=1)
        inner.release.set()
        async with client(InFlightLimit(inner, gate)) as http:
            with pytest.raises(RuntimeError):
                await http.get("/api/statements")
        assert gate.in_flight == 0

    run(scenario())


def test_non_api_paths_and_disabled_gate_are_not_limited():
    async def scenario():
        inner, gate = Held(), Admission(limit=1)
        inner.release.set()
        async with client(InFlightLimit(inner, gate)) as http:
            gate.in_flight = 1  # pretend the only API slot is busy
            assert (await http.get("/healthz")).status_code == 200
            assert (await http.get("/index.html")).status_code == 200
            assert (await asyncio.wait_for(http.get("/api/demo"), 2)).status_code == 503
            gate.limit = 0  # off
            assert (await http.get("/api/demo")).status_code == 200
        assert gate.shed == 1

    run(scenario())


@pytest.mark.parametrize("value", ["-1", "1025", "ten", ""])
def test_invalid_limits_are_rejected(value):
    with pytest.raises(ValueError, match="METER_MAX_IN_FLIGHT"):
        parse_limit(value)


def test_valid_limits():
    assert parse_limit("0") == 0
    assert parse_limit("16") == 16
    assert parse_limit("1024") == 1024


def test_app_refuses_to_start_with_an_invalid_limit(monkeypatch):
    for name in ("ADMIN_DATABASE_URL", "DATABASE_URL", "TEST_DATABASE_URL", "METER_RUNTIME_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("METER_RUNTIME_DATABASE_URL", "postgresql://unused@127.0.0.1:1/none")
    monkeypatch.setenv("METER_MAX_IN_FLIGHT", "-5")

    async def start():
        async with app_module.lifespan(app_module.app):
            pass

    with pytest.raises(ValueError, match="METER_MAX_IN_FLIGHT"):
        run(start())


def test_guard_runs_before_every_other_middleware():
    # Starlette runs the most recently added middleware first.
    assert app_module.app.user_middleware[0].cls is InFlightLimit


def test_snapshot_reports_limit_in_flight_and_shed():
    gate = Admission(limit=3, in_flight=1, shed=7)
    assert gate.snapshot() == {"limit": 3, "in_flight": 1, "shed": 7}


def test_admission_endpoint_reports_live_counters_and_is_never_shed():
    gate = app_module.admission
    before = (gate.limit, gate.in_flight, gate.shed)

    async def scenario():
        async with client(app_module.app) as http:
            gate.limit, gate.in_flight, gate.shed = 1, 1, 4  # the only API slot is busy
            full = await http.get("/internal/admission")
            assert full.status_code == 200
            assert full.json() == {"limit": 1, "in_flight": 1, "shed": 4}
            assert (await http.get("/api/demo")).status_code == 503  # shed
            assert (await http.get("/internal/admission")).json()["shed"] == 5

    try:
        run(scenario())
    finally:
        gate.limit, gate.in_flight, gate.shed = before
