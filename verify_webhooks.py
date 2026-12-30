"""Acceptance evidence for signed webhooks: a real API process, the restricted PostgreSQL logins and a real TLS
receiver that checks every signature with the reference Standard Webhooks library.

Scope, stated plainly: the verifier runs the dispatcher itself so it can point the receiver's public-looking
hostname at a local TLS server (address resolution and the trusted CA are the only substitutions; the
production static URL guard still runs on every send). The in-app dispatcher start-up check is covered by
tests/test_webhooks_pg.py, and the live deployment uses the unmodified deliver().
"""

import argparse
import hashlib
import http.server
import json
import os
import platform
import secrets
import socket
import ssl
import threading
import time
from collections import Counter
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

import httpx
import psycopg
import trustme
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from standardwebhooks.webhooks import Webhook, WebhookVerificationError

import webhooks
from bootstrap_runtime import bootstrap
from runtime_store import RuntimeStore
from verify_http import server
from verify_runtime_restore import fresh_database

ROOT = Path(__file__).resolve().parent
PUBLIC_URL = "https://meterwork.example"
RECEIVER = "receiver.example.com"


def usage(event_id, units, at="2026-10-05T12:00:00Z"):
    return {"id": event_id, "source": "webhook-acceptance", "occurred_at": at, "units": units}


class Receiver(http.server.BaseHTTPRequestHandler):
    """Behaves like a customer's endpoint: verifies with the reference library, then answers per path."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", "0")))
        state = self.server.state
        with state["lock"]:
            secret = state["secrets"].get(self.path)
            try:
                payload = Webhook(secret).verify(body, dict(self.headers))
                verified = True
            except (WebhookVerificationError, TypeError, ValueError):
                payload, verified = None, False
            state["log"].append(
                {
                    "path": self.path,
                    "id": self.headers.get("webhook-id"),
                    "verified": verified,
                    "payload": payload,
                }
            )
            plan = state["plans"].get(self.path, [])
            status = plan.pop(0) if plan else state["default"].get(self.path, 204)
        self.send_response(status)
        if 300 <= status < 400:
            self.send_header("location", f"https://{RECEIVER}/moved")
        self.send_header("content-length", "0")
        self.end_headers()


def start_receiver():
    ca = trustme.CA()
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert(RECEIVER).configure_cert(context)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    httpd.daemon_threads = True
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    httpd.state = {"lock": threading.Lock(), "secrets": {}, "plans": {}, "default": {}, "log": []}
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    client = ssl.create_default_context()
    ca.configure_trust(client)
    return httpd, client


def run(admin_url, *, messages=300, workers=4):
    checks, report = [], {}

    def check(name, condition, detail):
        checks.append({"name": name, "passed": bool(condition), "detail": detail})
        if not condition:
            raise AssertionError(name)

    runtime_password, dispatch_password = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    with fresh_database(admin_url, closed=False) as url:
        bootstrap(url, runtime_password, dispatch_password)
        runtime_url = make_conninfo(url, user="meter_api_runtime", password=runtime_password)
        dispatch_url = make_conninfo(url, user="meter_dispatch", password=dispatch_password)
        with psycopg.connect(url) as conn:
            report["postgresql"] = conn.execute("SHOW server_version").fetchone()[0]
        httpd, trust = start_receiver()
        state, receiver_port = httpd.state, httpd.server_address[1]

        def resolver(host, port, type=0):
            return [(socket.AF_INET, type, 6, "", ("127.0.0.1", port))]

        os.environ["METER_PUBLIC_URL"] = PUBLIC_URL
        try:
            with (
                server(ROOT, runtime_url, runtime=True) as api,
                httpx.Client(base_url=api.base_url) as hooks_client,
            ):

                def route(target, headers, body):
                    if target.startswith(PUBLIC_URL + "/api/hooks/inbox/"):
                        # The built-in inbox lives on the API under test; reach it over loopback HTTP.
                        return hooks_client.post(
                            target[len(PUBLIC_URL) :], content=body, headers=headers
                        ).status_code
                    host, _, path = webhooks.check_url(target)  # the production guard, unchanged
                    if host != RECEIVER:
                        raise webhooks.UnsafeDestination("unexpected host in acceptance run")
                    return webhooks.deliver(
                        f"https://{RECEIVER}:{receiver_port}{path}",
                        headers,
                        body,
                        resolver=resolver,
                        ssl_context=trust,
                        allow_private=True,
                    )

                def dispatcher(**options):
                    return webhooks.Dispatcher(
                        dispatch_url, send=route, schedule=(0,) * 7, jitter=0.0, **options
                    )

                def drain():
                    worker = dispatcher()
                    while worker.run_once():
                        pass
                    return worker

                def admin(query, *args):
                    with psycopg.connect(url, row_factory=dict_row) as conn:
                        return conn.execute(query, args).fetchall()

                token = api.post("/api/sandbox").json()["token"]
                auth = {"Authorization": f"Bearer {token}"}
                unsafe = [
                    "http://receiver.example.com/hook",
                    "https://169.254.169.254/latest/meta-data",
                    "https://localhost/hook",
                    "https://10.0.0.8/hook",
                    "https://receiver.example.com:8443/hook",
                    "https://user:secret@receiver.example.com/hook",
                ]
                refused = [
                    api.post("/api/webhooks", json={"url": u}, headers=auth).status_code for u in unsafe
                ]
                check(
                    "Unsafe destinations are refused at registration",
                    refused == [422] * len(unsafe),
                    "http, cloud metadata, localhost, private range, non-443 port, credentials in URL: all 422",
                )

                def create(body):
                    response = api.post("/api/webhooks", json=body, headers=auth)
                    assert response.status_code == 201, response.text
                    return response.json()

                good = create({"url": f"https://{RECEIVER}/good"})
                broken = create({"url": f"https://{RECEIVER}/broken"})
                inbox = create({"inbox": True})
                state["secrets"].update({"/good": good["secret"], "/broken": broken["secret"]})
                state["plans"]["/good"] = [500, 302]  # two failures, then the default 204
                state["default"]["/broken"] = 503
                fourth = api.post("/api/webhooks", json={"url": f"https://{RECEIVER}/x"}, headers=auth)
                listed = api.get("/api/webhooks", headers=auth).json()
                check(
                    "Three endpoints per sandbox; the secret is shown once",
                    fourth.status_code == 429
                    and len(listed) == 3
                    and all("secret" not in e and e["secret_hint"].endswith("...") for e in listed),
                    "The fourth registration is refused with 429, like the sandbox's other limits; "
                    "listings show only a 10-character hint",
                )

                for n, units in enumerate((120, 80, 45)):
                    assert api.post("/api/usage", json=usage(f"u{n}", units), headers=auth).status_code == 200
                first = api.post("/api/statements", json={"month": "2026-10"}, headers=auth).json()
                rows = admin(
                    "SELECT o.endpoint_id, s.xmin::text = o.xmin::text AS same_txn FROM webhook_outbox o "
                    "JOIN statements s ON s.tenant_id=o.tenant_id AND s.id=o.payload->'data'->>'statement_id'"
                )
                check(
                    "Publishing writes one event per endpoint in the statement's own transaction",
                    len(rows) == 3 and all(r["same_txn"] for r in rows),
                    "Outbox rows and the statement share one PostgreSQL transaction id (xmin)",
                )

                for _ in range(webhooks.MAX_ATTEMPTS + 1):
                    drain()
                deliveries = {
                    d["endpoint_id"]: d
                    for d in api.get("/api/webhooks/deliveries", headers=auth).json()
                    if d["event_type"] == "statement.published"
                }
                good_log = [e for e in state["log"] if e["path"] == "/good"]
                check(
                    "Failed attempts are retried with the same message id until a 2xx",
                    [a["outcome"] for a in deliveries[good["id"]]["attempt_log"]]
                    == ["retry", "retry", "delivered"]
                    and [a["error"] for a in deliveries[good["id"]]["attempt_log"][:2]]
                    == ["HTTP 500", "HTTP 302: redirects are not followed"]
                    and len({e["id"] for e in good_log}) == 1
                    and all(e["verified"] for e in good_log),
                    "HTTP 500, then a redirect (not followed), then 204; every attempt verified by the reference library",
                )
                check(
                    "A receiver that keeps failing is dead-lettered after 8 attempts",
                    deliveries[broken["id"]]["status"] == "dead"
                    and deliveries[broken["id"]]["attempts"] == webhooks.MAX_ATTEMPTS,
                    "Seven retries and one final attempt, each logged with its status",
                )
                state["default"]["/broken"] = 204
                event = deliveries[broken["id"]]["event_id"]
                again = api.post(f"/api/webhooks/deliveries/{event}/{broken['id']}/redeliver", headers=auth)
                drain()
                after = next(
                    d
                    for d in api.get("/api/webhooks/deliveries", headers=auth).json()
                    if d["event_id"] == event and d["endpoint_id"] == broken["id"]
                )
                broken_ids = {e["id"] for e in state["log"] if e["path"] == "/broken"}
                check(
                    "A dead-lettered message can be sent again and keeps its id",
                    again.status_code == 202
                    and after["status"] == "delivered"
                    and after["attempts"] == 9
                    and broken_ids == {event},
                    "Manual redelivery through the API; the receiver deduplicates on webhook-id",
                )

                seen = api.get(f"/api/webhooks/{inbox['id']}/inbox", headers=auth).json()
                forged_body = webhooks.encode_body(
                    {"type": "statement.published", "data": {"amount_microusd": 1}}
                )
                forged = webhooks.headers_for(webhooks.new_secret(), "msg_forged", forged_body)
                forged_status = api.post(
                    f"/api/hooks/inbox/{inbox['id']}", content=forged_body, headers=forged
                )
                seen_after = api.get(f"/api/webhooks/{inbox['id']}/inbox", headers=auth).json()
                check(
                    "The built-in inbox stores what arrives and flags forgeries",
                    len(seen) == 1
                    and seen[0]["signature_valid"]
                    and seen[0]["body"]["type"] == "statement.published"
                    and forged_status.status_code == 204
                    and seen_after[0]["signature_valid"] is False,
                    "The real delivery verifies with the endpoint secret; a message signed with another key does not",
                )

                assert api.post("/api/usage", json=usage("late", 30), headers=auth).status_code == 200
                second = api.post("/api/statements", json={"month": "2026-10"}, headers=auth).json()
                drain()
                revised = [
                    e
                    for e in state["log"]
                    if e["path"] == "/good" and e["payload"] and e["payload"]["type"] == "statement.revised"
                ]
                change = revised[0]["payload"]["data"]["change_microusd"] if revised else None
                check(
                    "A late event produces a statement.revised event carrying the change",
                    second["revision"] == 2
                    and change == second["amount_microusd"] - first["amount_microusd"] != 0,
                    f"Revision 2 changed the amount by {change} micro-USD; the event says the same",
                )

                other = api.post("/api/sandbox").json()["token"]
                other_auth = {"Authorization": f"Bearer {other}"}
                check(
                    "Another account sees and changes nothing",
                    api.get("/api/webhooks", headers=other_auth).json() == []
                    and api.get("/api/webhooks/deliveries", headers=other_auth).json() == []
                    and api.get(f"/api/webhooks/{inbox['id']}/inbox", headers=other_auth).status_code == 404
                    and api.post(
                        f"/api/webhooks/deliveries/{event}/{broken['id']}/redeliver", headers=other_auth
                    ).status_code
                    == 404,
                    "Row security scopes every webhook table to the bearer token's account",
                )

                runtime = RuntimeStore(runtime_url).scoped(token)
                tenant_id = runtime.authenticate(token)["id"]
                crash_event = runtime.enqueue_test(tenant_id, good["id"])["event_id"]

                def crash(row, status):
                    raise RuntimeError("simulated crash after the send, before recording the result")

                try:
                    dispatcher(lease_seconds=1, after_send=crash).run_once()
                except RuntimeError:
                    pass
                time.sleep(1.2)
                drain()
                crash_row = next(d for d in runtime.deliveries(tenant_id) if d["event_id"] == crash_event)
                crash_sends = [e for e in state["log"] if e["id"] == crash_event]
                check(
                    "A crash after sending leads to one more send with the same id, never a lost event",
                    [a["outcome"] for a in crash_row["attempt_log"]] == ["retry", "delivered"]
                    and len(crash_sends) == 2
                    and "lease expired" in crash_row["attempt_log"][0]["error"],
                    "At-least-once: the receiver saw the id twice and deduplicates on it",
                )

                before = len(state["log"])
                queued = [runtime.enqueue_test(tenant_id, good["id"])["event_id"] for _ in range(messages)]
                pool = [dispatcher(batch=10) for _ in range(workers)]
                started = time.perf_counter()
                threads = [
                    threading.Thread(target=lambda w=w: [None for _ in iter(w.run_once, 0)]) for w in pool
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(300)
                elapsed = time.perf_counter() - started
                batch = state["log"][before:]
                counts = Counter(e["id"] for e in batch)
                check(
                    f"{workers} concurrent dispatchers send each of {messages} messages exactly once",
                    len(batch) == messages
                    and set(counts) == set(queued)
                    and max(counts.values()) == 1
                    and all(e["verified"] for e in batch)
                    and sum(1 for w in pool if w.stats["claimed"]) >= 2,
                    "SKIP LOCKED leases split the work; no message was sent twice or skipped",
                )
                report["throughput"] = {
                    "messages": messages,
                    "dispatchers": workers,
                    "seconds": round(elapsed, 3),
                    "deliveries_per_second": round(messages / elapsed, 1),
                    "per_dispatcher_claimed": [w.stats["claimed"] for w in pool],
                    "scope": "loopback TLS receiver and local PostgreSQL on one machine; a new TLS connection per "
                    "message; not a production capacity claim",
                }

                with psycopg.connect(dispatch_url, row_factory=dict_row) as conn:
                    webhooks.verify_dispatch_role(conn)
                    conn.rollback()
                    try:
                        conn.execute("SELECT 1 FROM public.webhook_endpoints LIMIT 1")
                        denied = False
                    except psycopg.errors.InsufficientPrivilege:
                        denied = True
                with psycopg.connect(runtime_url) as conn:
                    try:
                        conn.execute("SELECT * FROM meter_api.claim_deliveries(1,30)")
                        runtime_denied = False
                    except psycopg.errors.InsufficientPrivilege:
                        runtime_denied = True
                check(
                    "Each login can do only its own job",
                    denied and runtime_denied,
                    "The dispatcher login executes two functions and reads no table (secrets included); "
                    "the API login cannot claim deliveries",
                )
                report["receiver_requests"] = len(state["log"])
                report["receiver_unverified"] = sum(1 for e in state["log"] if not e["verified"])
        finally:
            os.environ.pop("METER_PUBLIC_URL", None)
            httpd.shutdown()
            httpd.server_close()
    report["checks"] = checks
    report["passed"] = sum(c["passed"] for c in checks)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="local-evidence/webhooks-ci.json")
    parser.add_argument("--messages", type=int, default=300)
    args = parser.parse_args()
    output = Path(args.output)
    if output.exists():
        raise SystemExit("Choose a new evidence path; existing evidence is immutable")
    report = run(os.environ["TEST_DATABASE_URL"], messages=args.messages)
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "python": platform.python_version(),
        "libraries": {name: version(name) for name in ("standardwebhooks", "trustme", "psycopg", "fastapi")},
        **report,
        "source_files": {
            name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
            for name in (
                "webhooks.py",
                "webhook_schema.sql",
                "runtime_schema.sql",
                "runtime_store.py",
                "store.py",
                "app.py",
                "bootstrap_runtime.py",
                "verify_webhooks.py",
            )
        },
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, default=str) + "\n")
    print(json.dumps({"passed": report["passed"], "throughput": report["throughput"], "output": str(output)}))


if __name__ == "__main__":
    main()
