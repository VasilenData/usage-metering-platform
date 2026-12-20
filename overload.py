"""Per-worker cap on API requests in progress (load shedding).

Above the cap, a worker answers 503 at once instead of queueing the request.
The check runs before the body is read, before authentication, rate limiting
or any SQL, so a turned-away request has no side effect and is always safe to
retry. Queued work is what made latency climb to seconds past the measured
ceiling (docs/CAPACITY.md); turning the excess away keeps accepted requests fast.
"""

import json
from dataclasses import dataclass

MAX_LIMIT = 1024
BUSY_BODY = json.dumps(
    {
        "detail": "Server busy; request not accepted. Retry after 1 second.",
        "outcome": "not_accepted",
    },
    separators=(",", ":"),
).encode()


@dataclass
class Admission:
    """Counters for one worker process. Touched only on the event loop thread."""

    limit: int = 0  # 0 = off
    in_flight: int = 0
    shed: int = 0

    def snapshot(self):
        """Current counters for this worker process (each worker keeps its own)."""
        return {"limit": self.limit, "in_flight": self.in_flight, "shed": self.shed}


def parse_limit(value):
    """Validate METER_MAX_IN_FLIGHT: 0 (off) to MAX_LIMIT."""
    try:
        limit = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"METER_MAX_IN_FLIGHT must be an integer from 0 (off) to {MAX_LIMIT}") from None
    if not 0 <= limit <= MAX_LIMIT:
        raise ValueError(f"METER_MAX_IN_FLIGHT must be an integer from 0 (off) to {MAX_LIMIT}")
    return limit


class InFlightLimit:
    """Pure ASGI middleware: cheap enough to run when the worker CPU is saturated."""

    def __init__(self, app, admission, headers=(), prefix="/api/"):
        self.app = app
        self.admission = admission
        self.prefix = prefix
        self.busy_headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(BUSY_BODY)).encode()),
            (b"retry-after", b"1"),
            (b"cache-control", b"no-store"),
            *((name.lower().encode(), value.encode()) for name, value in headers),
        ]

    async def __call__(self, scope, receive, send):
        gate = self.admission
        if scope["type"] != "http" or not gate.limit or not scope["path"].startswith(self.prefix):
            await self.app(scope, receive, send)
            return
        if gate.in_flight >= gate.limit:
            gate.shed += 1
            await send({"type": "http.response.start", "status": 503, "headers": self.busy_headers})
            await send({"type": "http.response.body", "body": BUSY_BODY})
            return
        # No await between the check and the increment, so no lock is needed.
        gate.in_flight += 1
        try:
            await self.app(scope, receive, send)
        finally:
            gate.in_flight -= 1
