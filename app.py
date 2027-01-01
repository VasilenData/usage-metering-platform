"""Bounded public demo and tenant-authenticated usage API."""

import json
import logging
import math
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi import Path as PathParam
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator
from starlette.concurrency import run_in_threadpool
from starlette.routing import Match

from analytics import assigned_variant
from billing import month_bounds
from demo import overview, run_scenario
from overload import Admission, InFlightLimit, parse_limit
from rate_limits import TEMPORARY_DATABASE_ERRORS, DatabaseRateLimits
from runtime_store import RuntimeStore, open_pool
from store import BATCH_LIMIT, Capacity, Conflict
from webhooks import Dispatcher

logger = logging.getLogger("meter")
store = None
limits = DatabaseRateLimits(lambda: store)
admission = Admission()
dispatcher = None
BODY_LIMIT = 8192
# 100 usage events with every field at its longest come to about 37 KB.
BATCH_BODY_LIMIT = 65536
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "font-src 'self' https://vasilendata.github.io; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
}


@asynccontextmanager
async def lifespan(application):
    global store, dispatcher
    if any(
        os.environ.get(name)
        for name in ("ADMIN_DATABASE_URL", "DATABASE_URL", "TEST_DATABASE_URL", "METER_RUNTIME_PASSWORD")
    ):
        raise ValueError("HTTP process must not receive an administrative DATABASE_URL")
    runtime_url = os.environ["METER_RUNTIME_DATABASE_URL"]
    pool_size = int(os.environ.get("METER_DB_POOL_SIZE", "0"))
    if not 0 <= pool_size <= 64:
        raise ValueError("METER_DB_POOL_SIZE must be between 0 (off) and 64")
    admission.limit = parse_limit(os.environ.get("METER_MAX_IN_FLIGHT", "0"))
    pool = open_pool(runtime_url, pool_size) if pool_size else None
    try:
        store = RuntimeStore(runtime_url, pool=pool)
        dispatch_url = os.environ.get("METER_DISPATCH_DATABASE_URL")
        if dispatch_url:
            # Its own restricted login: it can claim and finish deliveries and nothing else. The first
            # connection checks that before the thread starts, so a wrong credential stops startup.
            dispatcher = Dispatcher(dispatch_url)
            dispatcher.connect().close()
            dispatcher.start()
        yield
    finally:
        if dispatcher is not None:
            dispatcher.stop()
            dispatcher = None
        if pool is not None:
            pool.close()


app = FastAPI(
    title="Meterwork - usage and product evidence",
    version="1.0.0",
    description=(
        "Every /api request body is JSON of at most 8 KB (64 KB for /api/usage/batch), nested at most 64 levels, "
        "with no duplicate keys, "
        "no non-finite numbers and no U+0000 in any string, because PostgreSQL cannot store it."
    ),
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FieldIssue(BaseModel):
    loc: list[str | int]
    msg: str
    type: str


class Problem(BaseModel):
    """Every error body. Schema violations list FastAPI's field issues; broken rules give one sentence."""

    detail: str | list[FieldIssue]


class Unavailable(Problem):
    outcome: Literal["unknown"] | None = Field(
        default=None, description="Set when a write may have committed; retry with the same event id"
    )


def problem(description, model=Problem):
    return {"model": model, "description": description}


# What each kind of route can answer besides success, so generated clients and Schemathesis see the real contract.
API_ERRORS = {
    400: problem("Content-Length is not a valid size"),
    413: problem("Body larger than 8 KB"),
    422: problem("Invalid JSON, a field that breaks the schema, or a broken business rule"),
    429: problem("Request allowance or sandbox capacity used up; see Retry-After"),
    503: problem("Database briefly unavailable or the worker is full; see Retry-After", Unavailable),
}
AUTH = {**API_ERRORS, 401: problem("Missing, invalid or expired sandbox bearer token")}
LOOKUP = {**AUTH, 404: problem("No such endpoint or delivery in this account")}
WRITE = {**AUTH, 409: problem("An event id was reused for different content")}
BATCH_WRITE = {
    **WRITE,
    409: problem("An event id was reused for different content; nothing in the batch was stored"),
    413: problem("Body larger than 64 KB"),
    422: problem(
        "Invalid JSON, a field that breaks the schema, or a broken business rule; nothing was stored"
    ),
    429: problem("Request allowance or sandbox capacity used up; nothing in the batch was stored"),
}


class Usage(StrictModel):
    model_config = ConfigDict(
        extra="forbid",
        # Negative units only correct an earlier original, so they need correction_of.
        json_schema_extra={
            "anyOf": [
                {"properties": {"units": {"minimum": 1}}},
                {"required": ["correction_of"], "properties": {"correction_of": {"type": "string"}}},
            ]
        },
    )
    id: str = Field(min_length=1, max_length=96, pattern=r"^[A-Za-z0-9_.:-]+$")
    source: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:/-]+$")
    occurred_at: AwareDatetime
    units: StrictInt = Field(
        ge=-100000,
        le=100000,
        json_schema_extra={"not": {"const": 0}},
        description="Non-zero integer literal (1, not 1.0); negative units correct an original",
    )
    correction_of: str | None = Field(
        default=None, min_length=1, max_length=96, pattern=r"^[A-Za-z0-9_.:-]+$"
    )

    @field_validator("occurred_at")
    @classmethod
    def valid_time(cls, value):
        if value < datetime(2026, 1, 1, tzinfo=UTC) or value > datetime.now(UTC) + timedelta(minutes=5):
            raise ValueError("Occurrence must be from 2026 onward and not in the future")
        return value


class UsageBatch(StrictModel):
    events: list[Usage] = Field(min_length=1, max_length=BATCH_LIMIT)


class Product(StrictModel):
    event_id: str = Field(min_length=1, max_length=96)
    actor_id: str = Field(min_length=1, max_length=96)
    event_name: Literal["signup", "activation", "api_call", "api_error", "exposure"]
    occurred_at: AwareDatetime
    properties: dict = Field(default_factory=dict)
    experiment_id: Literal["onboarding-v1"] | None = None
    variant: Literal["control", "treatment"] | None = None
    _time = field_validator("occurred_at")(Usage.valid_time.__func__)


class Assignment(StrictModel):
    actor_id: str = Field(min_length=1, max_length=96)
    experiment_id: Literal["onboarding-v1"] = "onboarding-v1"


class StatementRequest(StrictModel):
    month: str = Field(pattern=r"^20\d{2}-(0[1-9]|1[0-2])$")


class WebhookCreate(StrictModel):
    model_config = ConfigDict(
        extra="forbid",
        # Either a destination URL or the built-in test inbox; documented so clients and fuzzers know.
        json_schema_extra={
            "anyOf": [
                {"required": ["url"], "properties": {"url": {"type": "string"}}},
                {"required": ["inbox"], "properties": {"inbox": {"const": True}}},
            ]
        },
    )
    url: str | None = Field(
        default=None,
        min_length=12,
        max_length=512,
        pattern=r"^https://",
        description="Public https URL on port 443. Private, local and credential-bearing URLs are refused.",
    )
    inbox: StrictBool = False


ENDPOINT_PATH = PathParam(pattern=r"^we_[0-9a-f]{32}$")
MESSAGE_PATH = PathParam(pattern=r"^msg_[0-9a-f]{32}$")


def wake_dispatcher():
    if dispatcher is not None:
        dispatcher.wake()


class Scenario(StrictModel):
    scenario: Literal["replay", "late", "pricing", "isolation"]


def identity(request: Request):
    tenant = getattr(request.state, "identity", None)
    if not tenant:
        raise HTTPException(401, "A valid unexpired sandbox bearer token is required")
    return tenant


def request_store(request: Request):
    return request.state.runtime


def validate_json_body(body: bytes):
    """Reject ambiguous or non-storable JSON before authentication/SQL side effects."""

    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    def nonfinite(_):
        raise ValueError("Non-finite JSON number")

    value = json.loads(body, parse_constant=nonfinite, object_pairs_hook=object_pairs)
    pending = [(value, 0)]
    while pending:
        value, depth = pending.pop()
        if depth > 64:
            raise ValueError("JSON nesting exceeds 64 levels")
        if isinstance(value, str):
            if "\x00" in value:
                raise ValueError("JSON contains a null character")
            value.encode("utf-8", errors="strict")
        elif isinstance(value, float) and not math.isfinite(value):
            # A valid JSON exponent such as 1e400 also overflows Python floats.
            raise ValueError("Non-finite JSON number")
        elif isinstance(value, dict):
            pending.extend((key, depth + 1) for key in value)
            pending.extend((item, depth + 1) for item in value.values())
        elif isinstance(value, list):
            pending.extend((item, depth + 1) for item in value)


@app.middleware("http")
async def protections(request: Request, call_next):
    started = time.perf_counter()

    def protected(response):
        # Early middleware rejections need the same cache/security policy as success.
        response.headers.update(SECURITY_HEADERS)
        response.headers["Cache-Control"] = (
            "no-store"
            if request.url.path.startswith("/api/") or response.status_code >= 400
            else "public, max-age=60"
        )
        response.headers["Server-Timing"] = f"app;dur={(time.perf_counter() - started) * 1000:.2f}"
        return response

    if request.url.path.startswith("/api/"):
        peer = request.client.host if request.client else "unknown"

        def unavailable():
            return protected(
                JSONResponse(
                    {"detail": "Admission temporarily unavailable"}, 503, headers={"Retry-After": "2"}
                )
            )

        async def invalid(status, detail):
            allowed = await run_in_threadpool(limits.admit, "anonymous", peer)
            if allowed is None:
                return unavailable()
            if not allowed:
                return protected(
                    JSONResponse(
                        {"detail": "Request allowance exhausted; retry in one minute"},
                        429,
                        headers={"Retry-After": "60"},
                    )
                )
            return protected(JSONResponse({"detail": detail}, status))

        try:
            size = int(request.headers.get("content-length", "0"))
            if size < 0:
                raise ValueError("Negative content length")
        except ValueError:
            return await invalid(400, "Invalid content length")
        limit = BATCH_BODY_LIMIT if request.url.path == "/api/usage/batch" else BODY_LIMIT
        too_large = f"Request exceeds {limit // 1024}KB"
        if size > limit:
            return await invalid(413, too_large)
        chunks = []
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > limit:
                return await invalid(413, too_large)
            chunks.append(chunk)
        # Starlette's cached request replays this bounded body to call_next.
        request._body = b"".join(chunks)
        if request._body:
            try:
                validate_json_body(request._body)
            except (ValueError, UnicodeError, RecursionError):
                return await invalid(422, "Invalid or unsupported JSON body")
        header = request.headers.get("authorization", "")
        token = header[7:] if header.startswith("Bearer ") else None
        try:
            tenant = await run_in_threadpool(store.authenticate, token) if token else None
        except TEMPORARY_DATABASE_ERRORS:
            return unavailable()
        kind = "account" if tenant else "anonymous"
        # Forwarded headers are deliberately ignored: no trusted proxy is configured.
        key = tenant["id"] if tenant else (request.client.host if request.client else "unknown")
        allowed = await run_in_threadpool(limits.admit, kind, key, token=token, peer=peer)
        if allowed is None:
            return unavailable()
        if not allowed:
            return protected(
                JSONResponse(
                    {"detail": "Request allowance exhausted; retry in one minute"},
                    429,
                    headers={"Retry-After": "60"},
                )
            )
        request.state.identity = tenant
        request.state.runtime = store.scoped(token) if tenant else None
    try:
        return protected(await call_next(request))
    except TEMPORARY_DATABASE_ERRORS:
        # A lost database response can follow a commit. Do not imply rollback or
        # replay a write automatically; callers must preserve its event identity.
        return protected(
            JSONResponse(
                {"detail": "Database operation temporarily unavailable", "outcome": "unknown"},
                503,
                headers={"Retry-After": "2"},
            )
        )


# Added last, so it runs first: an overloaded worker turns requests away
# before they read a body, authenticate or touch the database.
app.add_middleware(InFlightLimit, admission=admission, headers=SECURITY_HEADERS.items())


@app.exception_handler(LookupError)
async def not_found(request, exc):
    return JSONResponse({"detail": str(exc) or "Not found"}, 404)


@app.exception_handler(ValueError)
async def domain_error(request, exc):
    status = 409 if isinstance(exc, Conflict) else 429 if isinstance(exc, Capacity) else 422
    return JSONResponse({"detail": str(exc)}, status)


@app.get("/healthz")
def health():
    with store.connection() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok", "version": "1.0.0"}


@app.get("/internal/admission")
def admission_status():
    # Counters of the worker that answers; not under /api/, so never shed itself.
    return admission.snapshot()


@app.get("/internal/webhooks")
def dispatcher_status():
    if dispatcher is None:
        return {"enabled": False}
    return {"enabled": True, **dispatcher.stats}


@app.get("/api/demo", responses=API_ERRORS)
def public_demo():
    return overview(store.scoped(demo=True), "demo")


@app.post("/api/sandbox", status_code=201, responses=API_ERRORS)
def sandbox():
    tenant, token = store.scoped().create_tenant()
    return {
        "token": token,
        "tenant_id": tenant["id"],
        "expires_at": tenant["expires_at"],
        "scope": tenant["scope"],
    }


@app.post("/api/demo/run", responses=API_ERRORS)
def exercise(body: Scenario):
    return run_scenario(store.scoped(), body.scenario)


@app.get("/api/overview", responses=AUTH)
def tenant_overview(tenant=Depends(identity), runtime=Depends(request_store)):
    return overview(runtime, tenant["id"])


@app.post("/api/usage", responses=WRITE)
def ingest(body: Usage, tenant=Depends(identity), runtime=Depends(request_store)):
    return runtime.ingest_usage(tenant["id"], body.model_dump())


@app.post("/api/usage/batch", responses=BATCH_WRITE)
def ingest_batch(body: UsageBatch, tenant=Depends(identity), runtime=Depends(request_store)):
    """Up to 100 usage events in one transaction. All are stored or none is; an error names events[i]."""
    return runtime.ingest_usage_batch(tenant["id"], [event.model_dump() for event in body.events])


@app.post("/api/events", responses=WRITE)
def event(body: Product, tenant=Depends(identity), runtime=Depends(request_store)):
    if body.event_name == "exposure":
        if body.experiment_id is None or body.variant != assigned_variant(body.actor_id, body.experiment_id):
            raise ValueError("Exposure must use the server-assigned experiment variant")
    return runtime.ingest_product(tenant["id"], body.model_dump())


@app.post("/api/assignment", responses=WRITE)
def assign(body: Assignment, tenant=Depends(identity), runtime=Depends(request_store)):
    variant = assigned_variant(body.actor_id, body.experiment_id)
    event_id = "assignment:" + str(uuid.uuid5(uuid.NAMESPACE_URL, body.experiment_id + ":" + body.actor_id))
    # Repeated assignments reuse the original immutable timestamp and event identity.
    with runtime.tenant(tenant["id"]) as conn:
        old = conn.execute("SELECT occurred_at FROM product_events WHERE event_id=%s", (event_id,)).fetchone()
    try:
        runtime.ingest_product(
            tenant["id"],
            {
                "event_id": event_id,
                "actor_id": body.actor_id,
                "event_name": "assignment",
                "occurred_at": old["occurred_at"] if old else datetime.now(UTC),
                "properties": {},
                "experiment_id": body.experiment_id,
                "variant": variant,
            },
        )
    except Conflict:
        # A concurrent first assignment may have committed between the lookup
        # and insertion. Accept only the same immutable assignment, not a reused
        # identity for a different event or experiment.
        with runtime.tenant(tenant["id"]) as conn:
            winner = conn.execute(
                "SELECT actor_id,event_name,experiment_id,variant,properties FROM product_events WHERE event_id=%s",
                (event_id,),
            ).fetchone()
        expected = {
            "actor_id": body.actor_id,
            "event_name": "assignment",
            "experiment_id": body.experiment_id,
            "variant": variant,
            "properties": {},
        }
        if winner != expected:
            raise
    return {"variant": variant, "event_id": event_id, "experiment_id": body.experiment_id}


@app.post("/api/statements", responses=AUTH)
def publish(body: StatementRequest, tenant=Depends(identity), runtime=Depends(request_store)):
    month_bounds(body.month)
    result = runtime.publish(tenant["id"], body.month)
    wake_dispatcher()
    return result


@app.get("/api/statements", responses=AUTH)
def statements(month: str | None = None, tenant=Depends(identity), runtime=Depends(request_store)):
    rows = runtime.snapshot(tenant["id"])[3]
    return [row for row in rows if month is None or row["month"] == month]


@app.post("/api/webhooks", status_code=201, responses=AUTH)
def create_webhook(body: WebhookCreate, tenant=Depends(identity), runtime=Depends(request_store)):
    return runtime.create_endpoint(
        tenant["id"], url=body.url, inbox=body.inbox, public_url=os.environ.get("METER_PUBLIC_URL")
    )


@app.get("/api/webhooks", responses=AUTH)
def list_webhooks(tenant=Depends(identity), runtime=Depends(request_store)):
    return runtime.list_endpoints(tenant["id"])


@app.get("/api/webhooks/deliveries", responses=AUTH)
def webhook_deliveries(tenant=Depends(identity), runtime=Depends(request_store)):
    return runtime.deliveries(tenant["id"])


@app.post("/api/webhooks/deliveries/{event_id}/{endpoint_id}/redeliver", status_code=202, responses=LOOKUP)
def redeliver(
    event_id: str = MESSAGE_PATH,
    endpoint_id: str = ENDPOINT_PATH,
    tenant=Depends(identity),
    runtime=Depends(request_store),
):
    result = runtime.redeliver(tenant["id"], event_id, endpoint_id)
    wake_dispatcher()
    return result


@app.post("/api/webhooks/{endpoint_id}/test", status_code=202, responses=LOOKUP)
def test_webhook(endpoint_id: str = ENDPOINT_PATH, tenant=Depends(identity), runtime=Depends(request_store)):
    result = runtime.enqueue_test(tenant["id"], endpoint_id)
    wake_dispatcher()
    return result


@app.get("/api/webhooks/{endpoint_id}/inbox", responses=LOOKUP)
def webhook_inbox(endpoint_id: str = ENDPOINT_PATH, tenant=Depends(identity), runtime=Depends(request_store)):
    return runtime.inbox(tenant["id"], endpoint_id)


@app.post(
    "/api/hooks/inbox/{endpoint_id}",
    status_code=204,
    responses={**API_ERRORS, 404: problem("No such inbox endpoint")},
)
async def inbox_receive(request: Request, endpoint_id: str = ENDPOINT_PATH):
    # A receiver anyone can call, like a real one. The body is already bounded (8 KB) and JSON-checked by the
    # middleware, and the request counted against the caller's anonymous allowance. Nothing is trusted here:
    # the account's inbox view checks every stored signature with the endpoint's secret.
    body = (await request.body()).decode()
    stored = await run_in_threadpool(store.inbox_receive, endpoint_id, request.headers, body)
    if not stored:
        raise HTTPException(404, "Unknown inbox endpoint")
    return Response(status_code=204)


@app.api_route(
    "/api/{rest:path}",
    methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"],
    include_in_schema=False,
)
def api_fallback(request: Request, rest: str):
    # Reached only when no API route fully matched. Without it the static site below answered
    # GET /api/sandbox with 404 and OPTIONS with "Allow: GET, HEAD", the site's methods, not the API's.
    allowed = set()
    for route in request.app.routes:
        if isinstance(route, APIRoute) and route.include_in_schema:
            if route.matches(request.scope)[0] is Match.PARTIAL:
                allowed |= route.methods
    if not allowed:
        raise HTTPException(404, "Not Found")
    return JSONResponse({"detail": "Method Not Allowed"}, 405, headers={"Allow": ", ".join(sorted(allowed))})


app.mount("/", StaticFiles(directory=Path(__file__).parent / "web", html=True), name="web")
