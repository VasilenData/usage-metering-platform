"""Measure the local HTTP API's stepped throughput ceiling with open-loop load."""

import argparse
import hashlib
import json
import os
import platform
import statistics
import subprocess
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import httpx
import psycopg
from psycopg.conninfo import make_conninfo

from bootstrap_runtime import configure_runtime
from demo import seed
from runtime_store import RuntimeStore
from store import Store
from verify_http import usage
from verify_multiworker import PressureSampler, database_counters, worker
from verify_runtime_restore import fresh_database
from verify_workload import quantile, sql_totals

ROOT = Path(__file__).resolve().parent
PASSWORD = "capacity-local-disposable-only-20261212"
DEFAULT_RATES = (20, 40, 80, 120, 160, 240, 320, 480)
DEFAULT_STEP_SECONDS = 15
TENANT_COUNT = 64
ACCOUNT_REQUEST_LIMIT = 120
CLIENT_THREADS = 512
CLIENT_CONNECTIONS_PER_WORKER = 256
MIN_TARGET_FRACTION = 0.95
MAX_NON_2XX_SHARE = 0.01
MAX_P95_LATENCY_MS = 500


def build_step_schedule(rates=DEFAULT_RATES, step_seconds=DEFAULT_STEP_SECONDS):
    """Return a validated, deterministic open-loop rate schedule."""
    rates = tuple(rates)
    if not rates or any(type(rate) is not int or rate < 1 for rate in rates):
        raise ValueError("Rates must be a non-empty sequence of positive integers")
    if tuple(sorted(set(rates))) != rates:
        raise ValueError("Rates must be strictly increasing")
    if type(step_seconds) is not int or not 1 <= step_seconds <= DEFAULT_STEP_SECONDS:
        raise ValueError("Use 1 to 15 seconds per step")
    return [
        {
            "step": index,
            "target_rps": rate,
            "offering_seconds": step_seconds,
            "requests": rate * step_seconds,
        }
        for index, rate in enumerate(rates, start=1)
    ]


def evaluate_step(step):
    """Apply the predeclared ceiling criteria to one measured step."""
    target = step["target_rps"]
    achieved = step["achieved_completed_rps"]
    non_2xx_share = step["non_2xx_share"]
    p95 = step["latency_ms"]["p95"]
    reasons = []
    if achieved < target * MIN_TARGET_FRACTION:
        reasons.append("achieved completed RPS was below 95% of target")
    if non_2xx_share >= MAX_NON_2XX_SHARE:
        reasons.append("non-2xx share was not below 1%")
    if p95 >= MAX_P95_LATENCY_MS:
        reasons.append("p95 latency was not below 500 ms")
    return {"passed": not reasons, "failure_reasons": reasons}


def select_capacity(steps):
    """Select the highest passing step and identify the first failing step."""
    evaluated = [(step, evaluate_step(step)) for step in steps]
    passing = [step for step, result in evaluated if result["passed"]]
    failed = [(step, result) for step, result in evaluated if not result["passed"]]
    ceiling = max(passing, key=lambda step: step["target_rps"]) if passing else None
    first_failure = failed[0] if failed else None
    return {
        "ceiling_rps": ceiling["target_rps"] if ceiling else None,
        "ceiling_step": ceiling["step"] if ceiling else None,
        "first_failing_step": (
            {
                "step": first_failure[0]["step"],
                "target_rps": first_failure[0]["target_rps"],
                "failure_reasons": first_failure[1]["failure_reasons"],
            }
            if first_failure
            else None
        ),
        "criterion": {
            "achieved_completed_rps_at_least_target_fraction": MIN_TARGET_FRACTION,
            "maximum_non_2xx_share_exclusive": MAX_NON_2XX_SHARE,
            "maximum_p95_latency_ms_exclusive": MAX_P95_LATENCY_MS,
        },
    }


def parse_rates(value):
    try:
        return tuple(int(part.strip()) for part in value.split(","))
    except ValueError as error:
        raise argparse.ArgumentTypeError("Rates must be comma-separated integers") from error


def _cpu_fields():
    path = Path("/proc/cpuinfo")
    if not path.exists():
        return {"model_name": None, "vendor_id": None, "family": None, "model_number": None}
    fields = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        fields.setdefault(key.strip(), value.strip())
    return {
        "model_name": fields.get("model name", "unknown"),
        "vendor_id": fields.get("vendor_id"),
        "family": fields.get("cpu family"),
        "model_number": fields.get("model"),
    }


def _memory_bytes():
    path = Path("/proc/meminfo")
    if not path.exists():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("MemTotal:"):
            return int(line.split()[1]) * 1024
    return None


def _affinity(pid):
    try:
        return sorted(os.sched_getaffinity(pid))
    except (AttributeError, OSError):
        return None


def _postgres_pid(admin_url):
    with psycopg.connect(admin_url) as conn:
        directory = Path(conn.execute("SHOW data_directory").fetchone()[0])
    return int((directory / "postmaster.pid").read_text(encoding="utf-8").splitlines()[0])


def machine_facts(admin_url):
    with psycopg.connect(admin_url) as conn:
        postgres_version = conn.execute("SHOW server_version").fetchone()[0]
        postgres_version_full = conn.execute("SELECT version()").fetchone()[0]
    postgres_pid = _postgres_pid(admin_url)
    return {
        "os": platform.platform(),
        "distribution": _distribution_name(),
        "cpu_count": os.cpu_count(),
        "cpu_from_proc_cpuinfo": _cpu_fields(),
        "ram_total_bytes_from_proc_meminfo": _memory_bytes(),
        "python": platform.python_version(),
        "postgres_version": postgres_version,
        "postgres_version_full": postgres_version_full,
        "cpu_pinning": {
            "benchmark_and_load_client_cpus": _affinity(os.getpid()),
            "postgres_server_cpus": _affinity(postgres_pid),
            "uvicorn_worker_cpus": "inherited from the benchmark process unless --worker-cpus is set; captured per step",
        },
    }


def _distribution_name():
    path = Path("/etc/os-release")
    if not path.exists():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.partition("=")[2].strip().strip('"')
    return None


def _is_2xx(sample):
    return sample["status"] is not None and 200 <= sample["status"] < 300


def _was_shed(sample):
    """A 503 the API marked as turned away before any work (safe to retry)."""
    return sample["status"] == 503 and sample.get("outcome") == "not_accepted"


def _request(client, index, due, target_rps, tokens, repetition, step_number):
    account = index % len(tokens)
    kind = index % 10
    method, path, payload, event_id = "GET", "/api/statements", None, None
    units = None
    if kind < 7:
        method, path = "POST", "/api/usage"
        event_id = f"cap-r{repetition}-s{step_number}-q{index}"
        units = index % 9 + 1
        payload = usage(event_id, units)
    elif kind == 9:
        method, path, payload = "POST", "/api/statements", {"month": "2026-10"}
    sent = time.perf_counter()
    status = None
    accepted = None
    outcome = None
    transport_error = None
    response_error = None
    try:
        response = client.request(
            method,
            path,
            json=payload,
            headers={"Authorization": "Bearer " + tokens[account]},
        )
        status = response.status_code
        if path == "/api/usage" and 200 <= status < 300:
            try:
                accepted = response.json().get("accepted")
            except (ValueError, AttributeError) as error:
                response_error = type(error).__name__
        elif status == 503:
            try:
                outcome = response.json().get("outcome")
            except (ValueError, AttributeError) as error:
                response_error = type(error).__name__
    except httpx.HTTPError as error:
        transport_error = type(error).__name__
    except Exception as error:  # Preserve unexpected client failures as measured errors.
        response_error = type(error).__name__
    finished = time.perf_counter()
    return {
        "account": account,
        "worker": index % 2,
        "method": method,
        "path": path,
        "event_id": event_id,
        "units": units,
        "status": status,
        "accepted": accepted,
        "outcome": outcome,
        "transport_error": transport_error,
        "response_error": response_error,
        "latency_ms": (finished - sent) * 1000,
        "scheduling_lag_ms": max(0, (sent - due) * 1000),
        "completed_at": finished,
        "target_rps": target_rps,
    }


def _open_loop_step(clients, tokens, schedule, repetition):
    target_rps = schedule["target_rps"]
    offering_seconds = schedule["offering_seconds"]
    request_count = schedule["requests"]
    started = time.perf_counter()
    futures = []
    with ThreadPoolExecutor(max_workers=CLIENT_THREADS) as pool:
        for index in range(request_count):
            due = started + index / target_rps
            delay = due - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            client = clients[index % 2]
            futures.append(
                pool.submit(
                    _request,
                    client,
                    index,
                    due,
                    target_rps,
                    tokens,
                    repetition,
                    schedule["step"],
                )
            )
        offering_end = started + offering_seconds
        remaining = offering_end - time.perf_counter()
        if remaining > 0:
            time.sleep(remaining)
        samples = [future.result() for future in futures]
    elapsed = max(sample["completed_at"] for sample in samples) - started
    return samples, elapsed


def _step_summary(schedule, samples, elapsed, pressure, counter_deltas, max_account_requests):
    statuses = Counter(
        str(sample["status"]) if sample["status"] is not None else "no_response" for sample in samples
    )
    status_categories = {
        "429": sum(sample["status"] == 429 for sample in samples),
        "503": sum(sample["status"] == 503 for sample in samples),
        "5xx": sum(sample["status"] is not None and 500 <= sample["status"] < 600 for sample in samples),
        "other_non_2xx": sum(
            sample["status"] is not None
            and not 200 <= sample["status"] < 300
            and sample["status"] not in {429, 503}
            for sample in samples
        ),
        "no_response": sum(sample["status"] is None for sample in samples),
    }
    http_non_2xx = sum(sample["status"] is None or not 200 <= sample["status"] < 300 for sample in samples)
    errors = sum(
        sample["status"] is None
        or not 200 <= sample["status"] < 300
        or sample["transport_error"] is not None
        or sample["response_error"] is not None
        for sample in samples
    )
    latencies = [sample["latency_ms"] for sample in samples]
    served = [sample["latency_ms"] for sample in samples if _is_2xx(sample)]
    shed = sum(_was_shed(sample) for sample in samples)
    path_counts = Counter(f"{sample['method']} {sample['path']}" for sample in samples)
    target_rps = schedule["target_rps"]
    result = {
        "step": schedule["step"],
        "target_rps": target_rps,
        "offering_seconds": schedule["offering_seconds"],
        "requests": len(samples),
        "elapsed_seconds": elapsed,
        "achieved_completed_rps": len(samples) / elapsed if elapsed else 0,
        "statuses": dict(sorted(statuses.items())),
        "status_categories": status_categories,
        "error_count": errors,
        "error_rate": errors / len(samples) if samples else 1,
        "non_2xx_count_including_no_response": http_non_2xx,
        "non_2xx_share": http_non_2xx / len(samples) if samples else 1,
        "latency_ms": {
            "p50": quantile(latencies, 0.50),
            "p95": quantile(latencies, 0.95),
            "p99": quantile(latencies, 0.99),
            "max": max(latencies, default=0),
        },
        # Overload view: what clients actually got done, and how fast.
        "goodput_2xx_rps": len(served) / elapsed if elapsed else 0,
        "latency_ms_2xx_only": {
            "p50": quantile(served, 0.50),
            "p95": quantile(served, 0.95),
            "p99": quantile(served, 0.99),
        },
        "shed_not_accepted_503": shed,
        "max_scheduling_lag_ms": max((sample["scheduling_lag_ms"] for sample in samples), default=0),
        "request_mix": dict(sorted(path_counts.items())),
        "client_threads": CLIENT_THREADS,
        "httpx_pool_connections_per_worker": CLIENT_CONNECTIONS_PER_WORKER,
        "tenants": TENANT_COUNT,
        "max_account_load_requests": max_account_requests,
        "account_request_limit_per_60_seconds": ACCOUNT_REQUEST_LIMIT,
        "database_pressure": pressure,
        "database_counter_deltas": counter_deltas,
    }
    result.update(evaluate_step(result))
    return result


def _check(checks, name, passed, details):
    checks.append({"name": name, "passed": bool(passed), "details": details})


def _reconcile(url, oracle_store, accounts, clients, samples, repetition, step_number, checks):
    accepted_by_account = {index: {} for index in range(len(accounts))}
    shed_by_account = {index: set() for index in range(len(accounts))}
    successful_usage_responses = True
    for sample in samples:
        if sample["path"] != "/api/usage":
            continue
        if sample["status"] == 200 and sample["accepted"] is True:
            accepted_by_account[sample["account"]][sample["event_id"]] = sample["units"]
        elif _was_shed(sample):
            # Turned away before any SQL: must not appear in the ledger.
            shed_by_account[sample["account"]].add(sample["event_id"])
        else:
            successful_usage_responses = False

    ledger_passed = successful_usage_responses
    ledger_details = []
    statement_passed = True
    statement_details = []
    with psycopg.connect(url) as conn:
        for account_index, (tenant, token) in enumerate(accounts):
            observed_rows = conn.execute(
                "SELECT id,units FROM public.usage_events WHERE tenant_id=%s AND source='http-exercise'",
                (tenant["id"],),
            ).fetchall()
            observed = {row[0]: row[1] for row in observed_rows}
            expected = accepted_by_account[account_index]
            shed_persisted = len(shed_by_account[account_index] & observed.keys())
            account_ledger_ok = (
                len(observed_rows) == len(observed) and observed == expected and shed_persisted == 0
            )
            ledger_passed = ledger_passed and account_ledger_ok
            ledger_details.append(
                {
                    "account": account_index,
                    "accepted": len(expected),
                    "persisted": len(observed_rows),
                    "shed_not_accepted": len(shed_by_account[account_index]),
                    "shed_but_persisted": shed_persisted,
                    "passed": account_ledger_ok,
                }
            )

            cutoff = datetime.now(UTC)
            oracle = sql_totals(oracle_store, tenant["id"], cutoff)
            response = clients[account_index % 2].post(
                "/api/statements",
                json={"month": "2026-10"},
                headers={"Authorization": "Bearer " + token},
            )
            account_statement_ok = response.status_code == 200
            actual = None
            if account_statement_ok:
                try:
                    document = response.json()
                    actual = {
                        "events": len(document["lines"]),
                        "units": document["total_units"],
                        "amount_microusd": document["amount_microusd"],
                    }
                    account_statement_ok = actual == oracle
                except (ValueError, KeyError, TypeError):
                    account_statement_ok = False
            statement_passed = statement_passed and account_statement_ok
            statement_details.append(
                {
                    "account": account_index,
                    "oracle": oracle,
                    "statement": actual,
                    "status": response.status_code,
                    "passed": account_statement_ok,
                }
            )
    _check(
        checks,
        f"run {repetition} step {step_number}: accepted usage events appear exactly once in the ledger"
        " and turned-away events not at all",
        ledger_passed,
        ledger_details,
    )
    _check(
        checks,
        f"run {repetition} step {step_number}: published statements match the independent SQL oracle",
        statement_passed,
        statement_details,
    )
    return ledger_passed, statement_passed


def _pin(pid, cpus):
    if cpus:
        os.sched_setaffinity(pid, cpus)


def _measure_one_step(admin_url, schedule, repetition, checks, machine, worker_cpus=None):
    offered_per_tenant = (schedule["requests"] + TENANT_COUNT - 1) // TENANT_COUNT
    if offered_per_tenant + 1 > ACCOUNT_REQUEST_LIMIT:
        raise ValueError("This step would exceed the per-account quota including final reconciliation")

    with (
        fresh_database(admin_url, closed=False) as url,
        tempfile.TemporaryDirectory(prefix="meter-capacity-") as private,
    ):
        oracle_store = Store(url)
        seed(oracle_store)
        configure_runtime(url, PASSWORD)
        runtime_url = make_conninfo(url, user="meter_api_runtime", password=PASSWORD)
        runtime = RuntimeStore(runtime_url)
        accounts = [runtime.scoped().create_tenant() for _ in range(TENANT_COUNT)]
        tokens = [token for _, token in accounts]
        marker_a = Path(private) / "worker-a.marker"
        marker_b = Path(private) / "worker-b.marker"
        with (
            worker(runtime_url, marker_a) as (process_a, ready_a),
            worker(runtime_url, marker_b) as (process_b, ready_b),
        ):
            _pin(process_a.pid, worker_cpus)
            _pin(process_b.pid, worker_cpus)
            machine["cpu_pinning"]["uvicorn_worker_cpus"] = {
                "worker_a": _affinity(process_a.pid),
                "worker_b": _affinity(process_b.pid),
            }
            limits = httpx.Limits(
                max_connections=CLIENT_CONNECTIONS_PER_WORKER,
                max_keepalive_connections=CLIENT_CONNECTIONS_PER_WORKER,
            )
            timeout = httpx.Timeout(15.0)
            with (
                httpx.Client(base_url=str(ready_a.base_url), limits=limits, timeout=timeout) as client_a,
                httpx.Client(base_url=str(ready_b.base_url), limits=limits, timeout=timeout) as client_b,
            ):
                clients = (client_a, client_b)
                before = database_counters(url)
                sampler = PressureSampler(url)
                sampler.thread.start()
                try:
                    samples, elapsed = _open_loop_step(clients, tokens, schedule, repetition)
                finally:
                    pressure = sampler.finish()
                time.sleep(1.1)
                after = database_counters(url)
                counter_deltas = {key: after[key] - before[key] for key in before}
                max_account_requests = max(Counter(sample["account"] for sample in samples).values())
                summary = _step_summary(
                    schedule, samples, elapsed, pressure, counter_deltas, max_account_requests
                )
                _check(
                    checks,
                    f"run {repetition} step {schedule['step']}: no account exceeded quota",
                    max_account_requests + 1 <= ACCOUNT_REQUEST_LIMIT,
                    {
                        "max_load_requests_per_account": max_account_requests,
                        "final_reconciliation_requests_per_account": 1,
                        "limit_per_60_seconds": ACCOUNT_REQUEST_LIMIT,
                        "http_429_count": int(summary["statuses"].get("429", 0)),
                    },
                )
                _check(
                    checks,
                    f"run {repetition} step {schedule['step']}: no unexpected HTTP 429 responses",
                    int(summary["statuses"].get("429", 0)) == 0,
                    {"http_429_count": int(summary["statuses"].get("429", 0))},
                )
                _check(
                    checks,
                    f"run {repetition} step {schedule['step']}: no PostgreSQL deadlocks",
                    counter_deltas["deadlocks"] == 0,
                    {"deadlock_delta": counter_deltas["deadlocks"]},
                )
                _reconcile(
                    url,
                    oracle_store,
                    accounts,
                    clients,
                    samples,
                    repetition,
                    schedule["step"],
                    checks,
                )
        summary["worker_distribution"] = {
            "worker_0": sum(1 for s in samples if s["worker"] == 0),
            "worker_1": sum(1 for s in samples if s["worker"] == 1),
        }
        return summary


def _bottleneck_observation(steps):
    lock_steps = [step for step in steps if step["database_pressure"]["max_lock_waiters"] > 0]
    if lock_steps:
        targets = [step["target_rps"] for step in lock_steps]
        return {
            "finding": "Sampled PostgreSQL lock waiters were observed during load.",
            "interpretation": (
                "This is consistent with contention in the shared account-admission lock, which "
                "serializes authenticated requests. The 50 ms sampler is not an exclusive profiler."
            ),
            "target_rates_with_sampled_lock_waiters": targets,
        }
    lag_steps = [step for step in steps if step["max_scheduling_lag_ms"] >= 50]
    if lag_steps:
        return {
            "finding": "The load scheduler showed at least 50 ms of maximum lag in one or more steps.",
            "interpretation": "Client scheduling pressure may affect the observed ceiling.",
            "target_rates_with_scheduler_lag": [step["target_rps"] for step in lag_steps],
        }
    return {
        "finding": "The available measurements did not isolate a single bottleneck.",
        "interpretation": "Use the per-step latency, scheduling lag, and database pressure measurements for context.",
        "target_rates_with_sampled_lock_waiters": [],
    }


def summarize_repeatability(runs):
    """Summarize run-to-run variation for rate steps present in every run."""
    if not runs:
        return {"runs_compared": 0, "by_target_rps": []}
    step_maps = [{step["target_rps"]: step for step in run_result["steps"]} for run_result in runs]
    common_rates = sorted(set.intersection(*(set(step_map) for step_map in step_maps)))
    comparisons = []
    for target_rps in common_rates:
        completed_values = [step_map[target_rps]["achieved_completed_rps"] for step_map in step_maps]
        p95_values = [step_map[target_rps]["latency_ms"]["p95"] for step_map in step_maps]
        comparisons.append(
            {
                "target_rps": target_rps,
                "achieved_completed_rps": {
                    "values": completed_values,
                    "mean": statistics.mean(completed_values),
                    "range": max(completed_values) - min(completed_values),
                    "population_variance": statistics.pvariance(completed_values),
                },
                "p95_latency_ms": {
                    "values": p95_values,
                    "mean": statistics.mean(p95_values),
                    "range": max(p95_values) - min(p95_values),
                    "population_variance": statistics.pvariance(p95_values),
                },
            }
        )
    return {"runs_compared": len(runs), "by_target_rps": comparisons}


def run(
    admin_url, *, repetitions=2, step_seconds=DEFAULT_STEP_SECONDS, rates=DEFAULT_RATES, worker_cpus=None
):
    schedule = build_step_schedule(rates, step_seconds)
    machine = machine_facts(admin_url)
    try:
        source_commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, stderr=subprocess.DEVNULL
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        source_commit = "unavailable"
    checks = []
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "source_commit": source_commit,
        "measurement": {
            "api": "local FastAPI application served by two independent Uvicorn processes",
            "client_model": "open-loop fixed-rate scheduling with pooled HTTPX clients",
            "request_mix": {
                "POST /api/usage": 0.7,
                "GET /api/statements": 0.2,
                "POST /api/statements": 0.1,
            },
            "steps": schedule,
            "repetitions": repetitions,
            "client_threads": CLIENT_THREADS,
            "runtime_db_pool_size_per_worker": int(os.environ.get("METER_DB_POOL_SIZE", "0")),
            "max_in_flight_per_worker": int(os.environ.get("METER_MAX_IN_FLIGHT", "0")),
            "httpx_pool_connections_per_worker": CLIENT_CONNECTIONS_PER_WORKER,
            "tenants_per_step": TENANT_COUNT,
            "per_account_allowance_per_60_seconds": ACCOUNT_REQUEST_LIMIT,
            "fresh_database_per_step": True,
            "ceiling_definition": {
                "achieved_completed_rps_minimum_fraction_of_target": MIN_TARGET_FRACTION,
                "non_2xx_share_strictly_below": MAX_NON_2XX_SHARE,
                "p95_latency_ms_strictly_below": MAX_P95_LATENCY_MS,
                "early_stop": "stop after two consecutive failing steps",
            },
        },
        "machine": machine,
        "checks": checks,
        "runs": [],
        "limitations": [
            "Loopback traffic on one local host and one local PostgreSQL cluster; no cloud, proxy, or production network path.",
            "Synthetic disposable tenants and usage events; results are not a production capacity guarantee.",
            "Each rate step starts with a fresh database to isolate quota windows; each step uses 64 tenants and reconciles one statement per tenant after load.",
            "Database lock pressure is sampled every 50 ms; short waits between samples can be missed.",
            "AI-assisted implementation and measurement design; results were generated by the local script and were not edited by hand.",
        ],
    }

    for repetition in range(1, repetitions + 1):
        run_started_at = datetime.now(UTC).isoformat()
        steps = []
        consecutive_failures = 0
        stopped_early = False
        for step_schedule in schedule:
            summary = _measure_one_step(admin_url, step_schedule, repetition, checks, machine, worker_cpus)
            steps.append(summary)
            if summary["passed"]:
                consecutive_failures = 0
            else:
                consecutive_failures += 1
                if consecutive_failures >= 2:
                    stopped_early = True
                    break
        capacity = select_capacity(steps)
        report["runs"].append(
            {
                "run": repetition,
                "started_at": run_started_at,
                "finished_at": datetime.now(UTC).isoformat(),
                "steps": steps,
                "capacity": capacity,
                "stopped_early_after_two_consecutive_failures": stopped_early,
                "bottleneck_observation": _bottleneck_observation(steps),
            }
        )
    report["run_to_run_variance"] = summarize_repeatability(report["runs"])
    report["all_correctness_checks_passed"] = all(check["passed"] for check in checks)
    report["source_files"] = {
        name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
        for name in (
            "app.py",
            "runtime_store.py",
            "runtime_schema.sql",
            "rate_limits.py",
            "store.py",
            "billing.py",
            "bootstrap_runtime.py",
            "verify_multiworker.py",
            "verify_runtime_restore.py",
            "verify_http.py",
            "verify_workload.py",
            "verify_capacity.py",
            "overload.py",
            "tests/test_capacity.py",
            "requirements.txt",
            "requirements-dev.txt",
        )
    }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="local-evidence/capacity.json")
    parser.add_argument("--step-seconds", type=int, default=DEFAULT_STEP_SECONDS)
    parser.add_argument("--rates", type=parse_rates, default=DEFAULT_RATES)
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument(
        "--db-pool-size",
        type=int,
        choices=range(0, 65),
        metavar="0-64",
        help="METER_DB_POOL_SIZE for both API workers (0 = one new connection per database call)",
    )
    parser.add_argument(
        "--max-in-flight",
        type=int,
        choices=range(0, 1025),
        metavar="0-1024",
        help="METER_MAX_IN_FLIGHT for both API workers (0 = no load shedding)",
    )
    parser.add_argument(
        "--worker-cpus",
        type=lambda v: {int(c) for c in v.split(",")},
        help="pin both API workers to these CPUs (e.g. 2,3) so the load client can run on other cores",
    )
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("Use at least one repetition")
    try:
        build_step_schedule(args.rates, args.step_seconds)
    except ValueError as error:
        parser.error(str(error))
    output = Path(args.output)
    if output.exists():
        parser.error("Choose a new evidence path; existing reports are immutable")
    if args.db_pool_size is not None:
        os.environ["METER_DB_POOL_SIZE"] = str(args.db_pool_size)  # inherited by the workers
    if args.max_in_flight is not None:
        os.environ["METER_MAX_IN_FLIGHT"] = str(args.max_in_flight)
    report = run(
        os.environ.get("TEST_DATABASE_URL") or os.environ["ADMIN_DATABASE_URL"],
        repetitions=args.runs,
        step_seconds=args.step_seconds,
        rates=args.rates,
        worker_cpus=args.worker_cpus,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "runs": [
                    {
                        "run": row["run"],
                        "ceiling_rps": row["capacity"]["ceiling_rps"],
                        "first_failing_step": row["capacity"]["first_failing_step"],
                    }
                    for row in report["runs"]
                ],
                "checks_passed": report["all_correctness_checks_passed"],
                "output": str(output),
            }
        )
    )
    if not report["all_correctness_checks_passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
