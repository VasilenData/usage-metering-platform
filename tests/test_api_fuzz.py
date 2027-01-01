"""Property-based API tests: Schemathesis reads the app's own OpenAPI document and generates
valid and invalid requests for every operation, run against PostgreSQL through the restricted
runtime login.

Every response must be one the document promises: no server error, a documented status code,
the documented content type and body schema, the right answer to an unsupported method, an
invalid request refused and a valid one accepted. Rate limits are out of scope here
(test_rate_limits and verify_multiworker cover them), so the fuzz run admits every request
instead of throttling at 120 a minute.

Some rules depend on the clock, on stored state or on storage, which OpenAPI cannot state, so
valid cases follow them before they are sent. Invalid cases are sent exactly as generated.
- Event times fall between 1 January 2026 and now.
- An exposure uses the variant the server assigned.
- A webhook URL names a public host on port 443.
- No string holds U+0000 (the API description says so: PostgreSQL cannot store it).
- Units are integer literals: JSON Schema counts 1.0 as an integer, the ledger refuses it.
- A correction names an original already in the ledger, so valid usage is sent as originals
  here; verify_workload and the ledger tests cover corrections.
"""

import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
import schemathesis
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, settings
from psycopg.conninfo import make_conninfo
from schemathesis import GenerationMode

import app as app_module
import webhooks
from analytics import assigned_variant
from bootstrap_runtime import bootstrap
from runtime_store import RuntimeStore
from verify_runtime_restore import fresh_database

RUNTIME_PASSWORD = "ci-runtime-disposable-only-20261113"
EXAMPLES = int(os.environ.get("METER_FUZZ_EXAMPLES", "40"))

pytestmark = pytest.mark.skipif("TEST_DATABASE_URL" not in os.environ, reason="needs PostgreSQL")


FIRST_OCCURRENCE = datetime(2026, 1, 1, tzinfo=UTC)
PUBLIC_HOOK = "https://hooks.example.com/meterwork"


class AdmitAll:
    def admit(self, *_, **__):
        return True


@asynccontextmanager
async def no_lifespan(_app):
    # The real lifespan refuses to start next to TEST_DATABASE_URL (an admin login); the store
    # below is wired to the restricted runtime login instead, as test_http_routes does.
    yield


@pytest.fixture(scope="module")
def runtime():
    with fresh_database(os.environ["TEST_DATABASE_URL"], closed=False) as admin_url:
        bootstrap(admin_url, RUNTIME_PASSWORD)
        url = make_conninfo(admin_url, user="meter_api_runtime", password=RUNTIME_PASSWORD)
        yield RuntimeStore(url)


@pytest.fixture(scope="module")
def api_schema(runtime):
    patch = pytest.MonkeyPatch()
    patch.setattr(app_module, "store", runtime)
    patch.setattr(app_module, "limits", AdmitAll())
    patch.setattr(app_module.app.router, "lifespan_context", no_lifespan)
    patch.setenv("METER_PUBLIC_URL", "https://meterwork.example")  # enables the built-in test inbox
    schema = schemathesis.openapi.from_asgi("/openapi.json", app_module.app)
    schema.config.generation.update(modes=["positive", "negative"], max_examples=EXAMPLES)
    yield schema
    patch.undo()


@pytest.fixture(scope="module")
def token(api_schema):
    return TestClient(app_module.app).post("/api/sandbox").json()["token"]


def inside_window(value):
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return value
    now = datetime.now(UTC)
    if moment.tzinfo is None or FIRST_OCCURRENCE <= moment <= now:
        return value
    span = int((now - FIRST_OCCURRENCE).total_seconds())
    return (FIRST_OCCURRENCE + timedelta(seconds=int(abs(moment.timestamp())) % span)).isoformat()


def without_nul(value):
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, list):
        return [without_nul(item) for item in value]
    if isinstance(value, dict):
        return {without_nul(key): without_nul(item) for key, item in value.items()}
    return value


def as_original(body):
    units = body.get("units")
    if isinstance(units, float) and units.is_integer():
        body["units"] = units = int(units)
    if body.pop("correction_of", None) is not None and isinstance(units, int):
        body["units"] = abs(units)


def follow_server_rules(case):
    if case.meta.generation.mode != GenerationMode.POSITIVE or not isinstance(case.body, dict):
        return
    case.body = body = without_nul(case.body)
    if "occurred_at" in body:
        body["occurred_at"] = inside_window(body["occurred_at"])
    if case.operation.path == "/api/usage":
        as_original(body)
    if case.operation.path == "/api/usage/batch" and isinstance(body.get("events"), list):
        for event in body["events"]:
            if isinstance(event, dict):
                if "occurred_at" in event:
                    event["occurred_at"] = inside_window(event["occurred_at"])
                as_original(event)
    if case.operation.path == "/api/events" and body.get("event_name") == "exposure":
        body["experiment_id"] = "onboarding-v1"
        body["variant"] = assigned_variant(body["actor_id"], "onboarding-v1")
    if case.operation.path == "/api/webhooks" and isinstance(body.get("url"), str):
        try:
            webhooks.check_url(body["url"])
        except webhooks.UnsafeDestination:
            body["url"] = PUBLIC_HOOK


schema = schemathesis.pytest.from_fixture("api_schema")


@schema.parametrize()
@settings(deadline=None, suppress_health_check=list(HealthCheck))
def test_every_operation_keeps_its_documented_contract(case, token):
    follow_server_rules(case)
    case.call_and_validate(headers={"Authorization": f"Bearer {token}"})
