"""Bounded smoke test of a deployed Meterwork URL; never a load or capacity test.

Exercises the public read paths and one sandbox tenant's write path:
ingest, exact retry (counted once), conflicting reuse (409), statement
publication, a correction and a second statement revision. It also registers
the built-in webhook test inbox and requires signed statement.published and
statement.revised deliveries whose amounts agree. Writes a JSON record with
status codes, timings and the checks that passed.

    python verify_live.py --base-url https://example.onrender.com --output docs/live/smoke.json
"""

import argparse
import json
import statistics
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx


def timed(client, method, path, **kwargs):
    start = time.perf_counter()
    response = client.request(method, path, **kwargs)
    return response, round((time.perf_counter() - start) * 1000, 1)


def run(base_url, output, timeout):
    output = Path(output)
    if output.exists():
        raise SystemExit("output already exists; choose a new filename")
    steps, checks = [], {}

    def record(name, response, ms):
        steps.append({"step": name, "status": response.status_code, "ms": ms})
        return response

    with httpx.Client(base_url=base_url, timeout=timeout, follow_redirects=False) as client:
        # Cold start: the free tier sleeps when idle, so the first request may wake it.
        first, first_ms = timed(client, "GET", "/healthz")
        record("healthz (first request, may include wake-up)", first, first_ms)
        checks["healthz_ok"] = first.status_code == 200 and first.json().get("status") == "ok"

        warm = []
        for i in range(5):
            r, ms = timed(client, "GET", "/healthz")
            record(f"healthz warm {i + 1}", r, ms)
            warm.append(ms)

        page = record("index page", *timed(client, "GET", "/"))
        checks["index_served"] = page.status_code == 200 and "<html" in page.text.lower()
        checks["security_headers"] = all(
            h in page.headers
            for h in ("content-security-policy", "x-content-type-options", "referrer-policy")
        )

        demo = record("public demo overview", *timed(client, "GET", "/api/demo"))
        checks["demo_overview"] = demo.status_code == 200 and demo.json().get("scope") == "synthetic-demo"

        anon = record("usage without token", *timed(client, "POST", "/api/usage", json={}))
        checks["write_requires_token"] = anon.status_code == 401

        sandbox = record("create sandbox tenant", *timed(client, "POST", "/api/sandbox"))
        checks["sandbox_created"] = sandbox.status_code == 201
        token = sandbox.json()["token"]
        auth = {"Authorization": f"Bearer {token}"}

        dispatcher = record("webhook dispatcher status", *timed(client, "GET", "/internal/webhooks"))
        checks["webhook_dispatcher_enabled"] = (
            dispatcher.status_code == 200 and dispatcher.json().get("enabled") is True
        )
        unsafe = record(
            "register a cloud-metadata webhook URL",
            *timed(
                client, "POST", "/api/webhooks", json={"url": "https://169.254.169.254/latest"}, headers=auth
            ),
        )
        checks["webhook_unsafe_url_refused"] = unsafe.status_code == 422
        inbox = record(
            "create webhook test inbox",
            *timed(client, "POST", "/api/webhooks", json={"inbox": True}, headers=auth),
        )
        endpoint = inbox.json() if inbox.status_code == 201 else {}
        checks["webhook_inbox_created"] = str(endpoint.get("secret", "")).startswith("whsec_") and str(
            endpoint.get("url", "")
        ).startswith(base_url + "/api/hooks/inbox/we_")

        now = datetime.now(UTC).replace(microsecond=0)
        month = now.strftime("%Y-%m")
        event_id = "smoke-" + uuid.uuid4().hex[:12]
        event = {
            "id": event_id,
            "source": "smoke/live",
            "occurred_at": (now - timedelta(minutes=5)).isoformat(),
            "units": 1200,
        }

        first_ingest = record("ingest usage", *timed(client, "POST", "/api/usage", json=event, headers=auth))
        retry = record(
            "exact retry of same event", *timed(client, "POST", "/api/usage", json=event, headers=auth)
        )
        conflict_body = dict(event, units=999)
        conflict = record(
            "same id, different units", *timed(client, "POST", "/api/usage", json=conflict_body, headers=auth)
        )
        checks["ingest_accepted"] = first_ingest.status_code == 200
        checks["retry_accepted"] = retry.status_code == 200
        checks["conflicting_reuse_rejected_409"] = conflict.status_code == 409

        overview = record("tenant overview", *timed(client, "GET", "/api/overview", headers=auth))
        metering = overview.json().get("metering", {}) if overview.status_code == 200 else {}
        checks["retry_counted_once"] = (
            metering.get("accepted_events") == 1 and metering.get("total_units") == 1200
        )

        stmt1 = record(
            "publish statement",
            *timed(client, "POST", "/api/statements", json={"month": month}, headers=auth),
        )
        correction = {
            "id": event_id + "-fix",
            "source": "smoke/live",
            "occurred_at": event["occurred_at"],  # a correction must keep the original's time
            "units": -200,
            "correction_of": event_id,
        }
        fix = record("ingest correction", *timed(client, "POST", "/api/usage", json=correction, headers=auth))
        stmt2 = record(
            "republish statement",
            *timed(client, "POST", "/api/statements", json={"month": month}, headers=auth),
        )
        listing = record(
            "list statements", *timed(client, "GET", "/api/statements", params={"month": month}, headers=auth)
        )
        checks["statement_published"] = stmt1.status_code == 200
        checks["correction_accepted"] = fix.status_code == 200
        checks["statement_republished"] = stmt2.status_code == 200
        revisions = listing.json() if listing.status_code == 200 else []
        checks["two_statement_revisions_kept"] = isinstance(revisions, list) and len(revisions) == 2

        # Both revisions should arrive, signed, within a minute; the inbox checks each signature on arrival.
        events = {}
        if endpoint.get("id"):
            deadline = time.monotonic() + 60
            while True:
                response, ms = timed(client, "GET", f"/api/webhooks/{endpoint['id']}/inbox", headers=auth)
                received = response.json() if response.status_code == 200 else []
                events = {m["body"]["type"]: m for m in received if isinstance(m.get("body"), dict)}
                if {
                    "statement.published",
                    "statement.revised",
                } <= events.keys() or time.monotonic() > deadline:
                    break
                time.sleep(2)
            record("webhook inbox after both revisions", response, ms)
        published = events.get("statement.published", {})
        revised = events.get("statement.revised", {})
        checks["webhooks_delivered_for_both_revisions"] = bool(published and revised)
        checks["webhook_signatures_valid"] = bool(
            published.get("signature_valid") and revised.get("signature_valid")
        )
        before, after = published.get("body", {}).get("data", {}), revised.get("body", {}).get("data", {})
        checks["revised_event_carries_the_change"] = (
            bool(before and after)
            and after.get("previous_revision") == before.get("revision")
            and after.get("amount_microusd") - before.get("amount_microusd") == after.get("change_microusd")
        )

        other = record("create second tenant", *timed(client, "POST", "/api/sandbox"))
        other_auth = {"Authorization": f"Bearer {other.json()['token']}"}
        isolated = record(
            "second tenant overview", *timed(client, "GET", "/api/overview", headers=other_auth)
        )
        checks["tenant_isolation"] = (
            isolated.status_code == 200 and isolated.json().get("metering", {}).get("accepted_events") == 0
        )

        # Batch ingestion, in the second tenant after its isolation check: all or nothing, and a retry is free.
        at = (now - timedelta(minutes=4)).isoformat()
        batch = {
            "events": [
                {"id": event_id + "-b1", "source": "smoke/batch", "occurred_at": at, "units": 40},
                {"id": event_id + "-b2", "source": "smoke/batch", "occurred_at": at, "units": 25},
                {
                    "id": event_id + "-b1-fix",
                    "source": "smoke/batch",
                    "occurred_at": at,
                    "units": -10,
                    "correction_of": event_id + "-b1",
                },
            ]
        }
        bad = {
            "events": [
                {"id": event_id + "-b3", "source": "smoke/batch", "occurred_at": at, "units": 5},
                {"id": event_id + "-b4", "source": "smoke/batch", "occurred_at": at, "units": -5},
            ]
        }
        stored = record(
            "batch of 3 with an in-batch correction",
            *timed(client, "POST", "/api/usage/batch", json=batch, headers=other_auth),
        )
        refused = record(
            "batch with one bad event",
            *timed(client, "POST", "/api/usage/batch", json=bad, headers=other_auth),
        )
        replayed = record(
            "exact retry of the batch",
            *timed(client, "POST", "/api/usage/batch", json=batch, headers=other_auth),
        )
        after_batches = record(
            "second tenant overview after batches", *timed(client, "GET", "/api/overview", headers=other_auth)
        )
        batch_metering = after_batches.json().get("metering", {}) if after_batches.status_code == 200 else {}
        checks["batch_all_or_nothing"] = (
            stored.status_code == 200
            and stored.json().get("accepted") == 3
            and refused.status_code == 422
            and str(refused.json().get("detail", "")).startswith("events[1]: ")
            and batch_metering.get("accepted_events") == 3
            and batch_metering.get("total_units") == 55
        )
        checks["batch_retry_counted_once"] = (
            replayed.status_code == 200
            and replayed.json().get("duplicates") == 3
            and batch_metering.get("total_units") == 55
        )

    result = {
        "generated_at": datetime.now(UTC).isoformat(),
        "base_url": base_url,
        "scope": "Bounded smoke test of the free-tier deployment. Not a load or capacity test.",
        "all_checks_passed": all(checks.values()),
        "checks": checks,
        "first_request_ms": first_ms,
        "warm_healthz_ms_median": statistics.median(warm),
        "steps": steps,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2) + "\n")
    print(
        json.dumps(
            {"all_checks_passed": result["all_checks_passed"], "checks": checks, "output": str(output)}
        )
    )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args()
    result = run(args.base_url.rstrip("/"), args.output, args.timeout)
    if not result["all_checks_passed"]:
        raise SystemExit("smoke test failed: " + ", ".join(k for k, ok in result["checks"].items() if not ok))
