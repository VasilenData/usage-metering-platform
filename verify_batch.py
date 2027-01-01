"""Measure what POST /api/usage/batch buys: usage events per second through one API worker, by batch size.

Each batch size gets a fresh database, 64 sandbox accounts and its own API worker. The load is closed-loop:
8 client threads send every request once, then send all of them again. Load shedding is off: a closed loop
of 8 cannot overload the worker, and at a cap of exactly 8 the worker turned some requests away with its safe
503 because a request counts as in flight until its response has been sent. The second pass must come back as duplicates only, and an independent SQL
query under the restricted runtime login must find exactly the events and units that were sent.
"""

import argparse
import hashlib
import json
import os
import statistics
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import httpx
from psycopg.conninfo import make_conninfo

from bootstrap_runtime import configure_runtime
from demo import seed
from runtime_store import RuntimeStore
from store import BATCH_LIMIT, Store
from verify_capacity import _affinity, _pin, machine_facts
from verify_http import usage
from verify_multiworker import database_counters, worker
from verify_runtime_restore import fresh_database
from verify_workload import quantile, sql_totals

ROOT = Path(__file__).resolve().parent
PASSWORD = "batch-local-disposable-only-20270101"
SIZES = (1, 10, 25, 50, 100)  # 1 = the single-event endpoint, POST /api/usage
TENANTS = 64  # the sandbox limit on active accounts
CLIENT_THREADS = 8
ACCOUNT_REQUEST_LIMIT = 120  # per account per rolling minute
EVENT_CAP = 500  # unique usage events per sandbox account


def events_per_account(size):
    """Both passes must fit one account's minute allowance and the sandbox event cap."""
    return min(400, 50 * size)


def plan(size, tokens):
    """The requests for one pass, interleaved across accounts so they rarely wait on one account's lock."""
    per_account = events_per_account(size)
    if 2 * per_account // size + 1 > ACCOUNT_REQUEST_LIMIT or per_account > EVENT_CAP:
        raise ValueError("This size would exceed an account's request allowance or event cap")
    requests = []
    for start in range(0, per_account, size):
        for account, token in enumerate(tokens):
            chunk = [usage(f"a{account}-e{n:04d}", 1 + n % 9) for n in range(start, start + size)]
            requests.append((account, token, chunk))
    return requests


def expected_units(size):
    return sum(1 + n % 9 for n in range(events_per_account(size)))


def send(client, size, item):
    account, token, chunk = item
    path, body = ("/api/usage", chunk[0]) if size == 1 else ("/api/usage/batch", {"events": chunk})
    started = time.perf_counter()
    response = client.post(path, json=body, headers={"Authorization": f"Bearer {token}"})
    elapsed = (time.perf_counter() - started) * 1000
    payload = (
        response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    )
    if size == 1:
        accepted, duplicates = int(payload.get("accepted", False)), int(payload.get("duplicate", False))
    else:
        accepted, duplicates = payload.get("accepted", 0), payload.get("duplicates", 0)
    return {
        "account": account,
        "status": response.status_code,
        "ms": elapsed,
        "events": len(chunk),
        "accepted": accepted,
        "duplicates": duplicates,
        "detail": None if 200 <= response.status_code < 300 else str(payload.get("detail"))[:80],
    }


def run_pass(client, size, requests):
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=CLIENT_THREADS) as pool:
        samples = list(pool.map(lambda item: send(client, size, item), requests))
    elapsed = time.perf_counter() - started
    latencies = [s["ms"] for s in samples]
    events = sum(s["events"] for s in samples)
    return samples, {
        "requests": len(samples),
        "events": events,
        "seconds": round(elapsed, 3),
        "events_per_second": round(events / elapsed, 1),
        "requests_per_second": round(len(samples) / elapsed, 1),
        "p50_ms": round(statistics.median(latencies), 2),
        "p95_ms": round(quantile(latencies, 0.95), 2),
        "p99_ms": round(quantile(latencies, 0.99), 2),
        "non_2xx": sum(1 for s in samples if not 200 <= s["status"] < 300),
        "statuses": dict(Counter(str(s["status"]) for s in samples)),
        "non_2xx_details": dict(Counter(s["detail"] for s in samples if s["detail"])),
        "accepted": sum(s["accepted"] for s in samples),
        "duplicates": sum(s["duplicates"] for s in samples),
    }


def check(checks, name, passed, details):
    checks.append({"name": name, "passed": bool(passed), "details": details})


def measure(admin_url, size, repetition, checks, worker_cpus):
    label = f"run {repetition} size {size}"
    with (
        fresh_database(admin_url, closed=False) as url,
        tempfile.TemporaryDirectory(prefix="meter-batch-") as private,
    ):
        oracle = Store(url)
        seed(oracle)
        configure_runtime(url, PASSWORD)
        runtime_url = make_conninfo(url, user="meter_api_runtime", password=PASSWORD)
        runtime = RuntimeStore(runtime_url)
        accounts = [runtime.scoped().create_tenant() for _ in range(TENANTS)]
        tokens = [token for _, token in accounts]
        requests = plan(size, tokens)
        with worker(runtime_url, Path(private) / "worker.marker") as (process, ready):
            _pin(process.pid, worker_cpus)
            limits = httpx.Limits(max_connections=CLIENT_THREADS, max_keepalive_connections=CLIENT_THREADS)
            with httpx.Client(base_url=str(ready.base_url), limits=limits, timeout=30) as client:
                for _ in range(20):
                    client.get("/healthz")
                before = database_counters(url)
                load_samples, load = run_pass(client, size, requests)
                replay_samples, replay = run_pass(client, size, requests)
                after = database_counters(url)
            cpus = _affinity(process.pid)
        per_account = events_per_account(size)
        sent = TENANTS * per_account
        check(
            checks,
            f"{label}: every request answered 2xx",
            load["non_2xx"] + replay["non_2xx"] == 0,
            {"load_non_2xx": load["non_2xx"], "replay_non_2xx": replay["non_2xx"]},
        )
        check(
            checks,
            f"{label}: first pass accepted every event",
            load["accepted"] == sent,
            {"sent": sent, "accepted": load["accepted"], "duplicates": load["duplicates"]},
        )
        check(
            checks,
            f"{label}: replay stored nothing new",
            (replay["accepted"], replay["duplicates"]) == (0, sent),
            {"accepted": replay["accepted"], "duplicates": replay["duplicates"]},
        )
        totals = {
            account["id"]: sql_totals(runtime.scoped(token), account["id"], datetime.now(UTC))
            for account, token in accounts
        }
        wrong = [
            tenant_id
            for tenant_id, row in totals.items()
            if (row["events"], row["units"]) != (per_account, expected_units(size))
        ]
        check(
            checks,
            f"{label}: independent SQL finds exactly the events and units sent",
            not wrong,
            {
                "accounts": len(totals),
                "events_each": per_account,
                "units_each": expected_units(size),
                "accounts_wrong": len(wrong),
            },
        )
        counted = sum(oracle.describe(account["id"])["duplicate_events"] for account, _ in accounts)
        check(
            checks,
            f"{label}: duplicate counters match the replay",
            counted == sent,
            {"duplicate_events": counted, "expected": sent},
        )
        check(
            checks,
            f"{label}: no PostgreSQL deadlocks",
            after["deadlocks"] == before["deadlocks"],
            {"deadlock_delta": after["deadlocks"] - before["deadlocks"]},
        )
        return {
            "size": size,
            "endpoint": "POST /api/usage" if size == 1 else "POST /api/usage/batch",
            "repetition": repetition,
            "accounts": TENANTS,
            "events_per_account": per_account,
            "worker_cpus": cpus,
            "load": load,
            "replay": replay,
            "database_commits": after["commits"] - before["commits"],
        }


def summarize(results):
    summary = []
    for size in sorted({r["size"] for r in results}):
        runs = [r for r in results if r["size"] == size]
        rates = [r["load"]["events_per_second"] for r in runs]
        summary.append(
            {
                "size": size,
                "endpoint": runs[0]["endpoint"],
                "runs": len(runs),
                "median_events_per_second": round(statistics.median(rates), 1),
                "min_events_per_second": min(rates),
                "max_events_per_second": max(rates),
                "median_requests_per_second": round(
                    statistics.median(r["load"]["requests_per_second"] for r in runs), 1
                ),
                "median_p50_ms": round(statistics.median(r["load"]["p50_ms"] for r in runs), 2),
                "median_p95_ms": round(statistics.median(r["load"]["p95_ms"] for r in runs), 2),
            }
        )
    single = next((s for s in summary if s["size"] == 1), None)
    if single:
        for row in summary:
            row["speedup_vs_single"] = round(
                row["median_events_per_second"] / single["median_events_per_second"], 1
            )
    return summary


def run(admin_url, *, sizes=SIZES, repetitions=3, worker_cpus=None):
    if any(size < 1 or size > BATCH_LIMIT for size in sizes):
        raise ValueError(f"Batch sizes must be 1 to {BATCH_LIMIT}")
    checks, results = [], []
    machine = machine_facts(admin_url)
    for repetition in range(1, repetitions + 1):
        for size in sizes:
            results.append(measure(admin_url, size, repetition, checks, worker_cpus))
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "scope": (
            "One API worker and PostgreSQL on one machine over loopback; closed-loop load from "
            f"{CLIENT_THREADS} client threads. Not a hosted or production measurement."
        ),
        "worker_settings": {
            "METER_DB_POOL_SIZE": os.environ.get("METER_DB_POOL_SIZE", "0"),
            "METER_MAX_IN_FLIGHT": os.environ.get("METER_MAX_IN_FLIGHT", "0"),
        },
        "machine": machine,
        "summary": summarize(results),
        "results": results,
        "checks": checks,
        "all_checks_passed": all(c["passed"] for c in checks),
        "source_files": {
            name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
            for name in ("app.py", "store.py", "runtime_store.py", "runtime_schema.sql", "verify_batch.py")
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="local-evidence/batch.json")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--sizes", type=lambda v: tuple(int(s) for s in v.split(",")), default=SIZES)
    parser.add_argument("--worker-cpus", type=lambda v: {int(c) for c in v.split(",")})
    args = parser.parse_args()
    output = Path(args.output)
    if output.exists():
        parser.error("Choose a new evidence path; existing reports are immutable")
    # Inherited by the API worker: compose.yaml's pool size, with load shedding off (see the docstring).
    os.environ.setdefault("METER_DB_POOL_SIZE", "10")
    os.environ.setdefault("METER_MAX_IN_FLIGHT", "0")
    report = run(
        os.environ.get("TEST_DATABASE_URL") or os.environ["ADMIN_DATABASE_URL"],
        sizes=args.sizes,
        repetitions=args.runs,
        worker_cpus=args.worker_cpus,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(
        json.dumps({"summary": report["summary"], "all_checks_passed": report["all_checks_passed"]}, indent=1)
    )
    if not report["all_checks_passed"]:
        raise SystemExit("A check failed; see the report")


if __name__ == "__main__":
    main()
