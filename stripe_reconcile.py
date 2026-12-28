"""Reconcile Meterwork statements against Stripe's invoice engine, in a Stripe sandbox.

Meterwork rates usage in integer microUSD and rounds once, half-up, at the statement total.
Stripe prices each invoice line from a sub-cent unit price and rounds each line half-up.
This script bills every statement revision in Stripe the way a finance team would: revision 1
becomes an invoice with one line per price version, and each later revision becomes a native
Stripe invoice revision (the earlier invoice is voided and kept, like Meterwork keeps its
earlier statement). It reads Stripe's own amounts back and explains every cent of difference.

    STRIPE_API_KEY=rk_test_... python stripe_reconcile.py run --output docs/stripe/reconcile-<date>.json
    python stripe_reconcile.py verify docs/stripe/reconcile-<date>.json   # offline: stdlib + billing.py

Inputs: the finance bundle exported by the HTTP/PostgreSQL exercise (two accounts, a late
correction) plus a seeded synthetic workload rated by billing.rate. Test mode only: no money moves.
"""

import argparse
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from billing import digest, rate
from statement_diff import compare_statements

ROOT = Path(__file__).resolve().parent
BUNDLE = ROOT / "web" / "finance-bridge" / "bundle-002"
MONTH = "2026-10"
SEED = 20261228
PRICES = (
    ("standard-v1", "2026-01-01T00:00:00+00:00", 250),
    ("standard-v2", "2026-10-15T00:00:00+00:00", 200),
)
FIRST_CUTOFF = "2026-11-01T00:00:00+00:00"
SECOND_CUTOFF = "2026-11-10T00:00:00+00:00"


def half_up_cents(amount_microusd):
    """Meterwork's invoice policy (finance_export.invoice_rounding), for any sign."""
    sign = -1 if amount_microusd < 0 else 1
    return sign * ((abs(amount_microusd) + 5000) // 10000)


def unit_amount_decimal(price_microusd):
    """Stripe unit prices are in cents and may have up to 12 decimal places."""
    return format(Decimal(price_microusd) / Decimal(10000), "f").rstrip("0").rstrip(".") or "0"


# ---------- inputs ----------


def statement(events, prices, tenant, known_at, revision):
    doc = rate(events, prices, tenant_id=tenant, month=MONTH, known_at=known_at)
    return dict(doc, id=f"{tenant}-r{revision}", revision=revision, created_at=known_at, known_at=known_at)


def generated(accounts=48, seed=SEED):
    """Seeded synthetic accounts: usage on both sides of the 15 Oct price change, some late corrections."""
    rng = random.Random(seed)
    start = datetime(2026, 10, 1, tzinfo=UTC)
    cases = []
    for i in range(accounts):
        tenant = f"synthetic-{i:02d}"
        prices = [
            {
                "tenant_id": tenant,
                "id": pid,
                "effective_from": eff,
                "unit_price_microusd": p,
                "recorded_at": eff,
            }
            for pid, eff, p in PRICES
        ]
        events = []
        for n in range(rng.randint(1, 9)):
            occurred = start + timedelta(seconds=rng.randrange(31 * 86400 - 3600))
            events.append(
                {
                    "tenant_id": tenant,
                    "source": "api",
                    "id": f"e{n}",
                    "occurred_at": occurred.isoformat(),
                    "received_at": (occurred + timedelta(minutes=rng.randint(0, 90))).isoformat(),
                    "units": rng.randint(10_000, 400_000),
                    "correction_of": None,
                }
            )
        cutoffs = [FIRST_CUTOFF]
        if rng.random() < 0.4:  # a second revision: a correction, late usage, or both
            cutoffs.append(SECOND_CUTOFF)
            if rng.random() < 0.7:
                original = rng.choice(events)
                events.append(
                    dict(
                        original,
                        id=original["id"] + "-fix",
                        units=-rng.randint(1, original["units"] - 1),
                        received_at="2026-11-05T09:00:00+00:00",
                        correction_of=original["id"],
                    )
                )
            if rng.random() < 0.6 or events[-1]["correction_of"] is None:
                occurred = start + timedelta(seconds=rng.randrange(31 * 86400 - 3600))
                events.append(
                    {
                        "tenant_id": tenant,
                        "source": "api",
                        "id": "late",
                        "occurred_at": occurred.isoformat(),
                        "received_at": "2026-11-06T15:00:00+00:00",
                        "units": rng.randint(1_000, 200_000),
                        "correction_of": None,
                    }
                )
        docs = [statement(events, prices, tenant, c, r) for r, c in enumerate(cutoffs, 1)]
        cases.append(
            {
                "account": tenant,
                "customer": tenant,
                "input": "synthetic",
                "events": events,
                "prices": prices,
                "statements": docs,
            }
        )
    return cases


def from_bundle(path=BUNDLE):
    """The finance bundle exported from the real HTTP/PostgreSQL exercise (docs/FINANCE_BRIDGE.md)."""
    accounts = json.loads((path / "accounts.json").read_text())
    statements = json.loads((path / "statements.json").read_text())
    sources = {s["account_id"]: s for s in json.loads((path / "source_snapshots.json").read_text())}
    cases = []
    for a in sorted(accounts, key=lambda a: a["customer_id"]):
        docs = sorted(
            (d for d in statements if d["tenant_id"] == a["account_id"]), key=lambda d: d["revision"]
        )
        src = sources[a["account_id"]]
        cases.append(
            {
                "account": a["account_id"],
                "customer": a["customer_id"],
                "input": "finance_bundle",
                "events": src["events"],
                "prices": src["prices"],
                "statements": docs,
            }
        )
    return cases


def units_by_version(doc):
    out = defaultdict(int)
    for line in doc["lines"]:
        out[line["price_version"]] += line["units"]
    return dict(sorted(out.items()))


def price_of(doc):
    return {line["price_version"]: line["unit_price_microusd"] for line in doc["lines"]}


# ---------- Stripe ----------


def form(params, prefix=""):
    pairs = []
    for key, value in params.items():
        name = f"{prefix}[{key}]" if prefix else key
        if isinstance(value, dict):
            pairs += form(value, name)
        elif isinstance(value, bool):
            pairs.append((name, "true" if value else "false"))
        elif value is not None:
            pairs.append((name, str(value)))
    return pairs


class Stripe:
    """Minimal Stripe REST client: form-encoded POSTs, idempotency keys, retry on 429 and 5xx."""

    def __init__(self, key, base="https://api.stripe.com/v1", pause=0.06):
        self.key, self.base, self.pause, self.calls = key, base, pause, 0

    def __call__(self, method, path, params=None, key=None):
        params = params or {}
        url = self.base + path
        data = None
        if method == "GET" and params:
            url += "?" + urllib.parse.urlencode(form(params))
        elif method == "POST":
            data = urllib.parse.urlencode(form(params)).encode()
        headers = {"Authorization": f"Bearer {self.key}"}
        if key and method == "POST":
            headers["Idempotency-Key"] = key
        for attempt in range(6):
            self.calls += 1
            time.sleep(self.pause)
            try:
                with urllib.request.urlopen(
                    urllib.request.Request(url, data, headers, method=method), timeout=60
                ) as r:
                    return json.load(r)
            except urllib.error.HTTPError as err:
                body = err.read().decode()
                if err.code in (429, 500, 502, 503) and attempt < 5:
                    time.sleep(2**attempt)
                    continue
                raise RuntimeError(f"{method} {path} -> {err.code}: {body[:400]}") from None
        raise AssertionError("unreachable")


def lines(stripe, invoice_id):
    return stripe("GET", f"/invoices/{invoice_id}/lines", {"limit": 100})["data"]


def record(invoice, invoice_lines, revision, statement_id):
    return {
        "revision": revision,
        "statement_id": statement_id,
        "invoice": invoice["id"],
        "status": invoice["status"],
        "total": invoice["total"],
        "from_invoice": (invoice.get("from_invoice") or {}).get("invoice"),
        "lines": sorted(
            (
                {
                    "price_version": line["metadata"]["price_version"],
                    "quantity": line["quantity"],
                    "unit_amount_decimal": line["pricing"]["unit_amount_decimal"],
                    "amount": line["amount"],
                }
                for line in invoice_lines
            ),
            key=lambda x: x["price_version"],
        ),
    }


def bill(stripe, case, price_ids, run):
    """Revision 1 -> invoice; revision n -> Stripe invoice revision of n-1 with the new quantities."""
    k = f"{run}:{case['account']}"
    customer = stripe(
        "POST",
        "/customers",
        {"name": case["customer"], "metadata": {"meterwork_account": case["account"], "run": run}},
        k + ":c",
    )
    docs = case["statements"]
    first = docs[0]
    for version, qty in units_by_version(first).items():
        if qty:
            stripe(
                "POST",
                "/invoiceitems",
                {
                    "customer": customer["id"],
                    "pricing": {"price": price_ids[version]},
                    "quantity": qty,
                    "metadata": {"price_version": version},
                },
                f"{k}:r1:{version}",
            )
    inv = stripe(
        "POST",
        "/invoices",
        {
            "customer": customer["id"],
            "pending_invoice_items_behavior": "include",
            "auto_advance": False,
            "metadata": {"meterwork_statement": first["id"]},
        },
        k + ":r1",
    )
    inv = stripe("POST", f"/invoices/{inv['id']}/finalize", {"auto_advance": False}, k + ":r1:f")
    documents = [record(inv, lines(stripe, inv["id"]), 1, first["id"])]
    bridges = []
    for before, after in zip(docs, docs[1:]):
        bridge = compare_statements(before, after)
        if bridge["summary"]["price_change"]["lines"]:
            raise NotImplementedError("Backdated price changes are not mapped to Stripe yet")
        bridges.append(
            {
                "to_revision": after["revision"],
                "summary": bridge["summary"],
                "delta_amount_microusd": bridge["delta_amount_microusd"],
            }
        )
        r = after["revision"]
        draft = stripe(
            "POST",
            "/invoices",
            {"from_invoice": {"invoice": inv["id"], "action": "revision"}, "auto_advance": False},
            f"{k}:r{r}:revision",
        )
        stripe(
            "POST",
            f"/invoices/{draft['id']}",
            {"metadata": {"meterwork_statement": after["id"]}},
            f"{k}:r{r}:m",
        )
        want = units_by_version(after)
        have = {line["metadata"]["price_version"]: line for line in lines(stripe, draft["id"])}
        for version, qty in want.items():
            if version in have:
                if not qty:
                    raise NotImplementedError(
                        "A price version fell to zero units; removing Stripe lines is not mapped"
                    )
                if have[version]["quantity"] != qty:
                    stripe(
                        "POST",
                        f"/invoices/{draft['id']}/lines/{have[version]['id']}",
                        {"quantity": qty},
                        f"{k}:r{r}:{version}",
                    )
            elif qty:
                stripe(
                    "POST",
                    "/invoiceitems",
                    {
                        "customer": customer["id"],
                        "invoice": draft["id"],
                        "pricing": {"price": price_ids[version]},
                        "quantity": qty,
                        "metadata": {"price_version": version},
                    },
                    f"{k}:r{r}:{version}:new",
                )
        inv = stripe("POST", f"/invoices/{draft['id']}/finalize", {"auto_advance": False}, f"{k}:r{r}:f")
        documents.append(record(inv, lines(stripe, inv["id"]), r, after["id"]))
    for doc in documents[:-1]:  # the superseded invoices, as Stripe holds them now
        doc["status"] = stripe("GET", f"/invoices/{doc['invoice']}")["status"]
    return customer["id"], documents, bridges


def account_row(case, customer_id, documents, bridges):
    revisions = [
        {
            "revision": d["revision"],
            "statement_id": d["id"],
            "total_units": d["total_units"],
            "amount_microusd": d["amount_microusd"],
            "invoice_cents": half_up_cents(d["amount_microusd"]),
            "units_by_version": units_by_version(d),
            "known_at": d["known_at"],
        }
        for d in case["statements"]
    ]
    current = documents[-1]
    expected_line_cents = sum(
        half_up_cents(qty * price_of(case["statements"][-1])[v])
        for v, qty in units_by_version(case["statements"][-1]).items()
    )
    return {
        "account": case["account"],
        "customer": case["customer"],
        "input": case["input"],
        "stripe_customer": customer_id,
        "meterwork": revisions,
        "bridges": bridges,
        "stripe": documents,
        "meterwork_invoice_cents": revisions[-1]["invoice_cents"],
        "stripe_invoice_cents": current["total"],
        "difference_cents": current["total"] - revisions[-1]["invoice_cents"],
        "per_line_rounding_cents": expected_line_cents - revisions[-1]["invoice_cents"],
        "source": {"events": case["events"], "prices": case["prices"]},
    }


def summarize(rows):
    docs = [d for r in rows for d in r["stripe"]]
    diffs = [r["difference_cents"] for r in rows]
    return {
        "accounts": len(rows),
        "from_finance_bundle": sum(r["input"] == "finance_bundle" for r in rows),
        "synthetic": sum(r["input"] == "synthetic" for r in rows),
        "meterwork_statement_revisions": sum(len(r["meterwork"]) for r in rows),
        "stripe_invoices": len(docs),
        "stripe_invoice_revisions": sum(d["from_invoice"] is not None for d in docs),
        "superseded_invoices_void": sum(d["status"] == "void" for r in rows for d in r["stripe"][:-1]),
        "stripe_lines": sum(len(d["lines"]) for d in docs),
        "accounts_exact_to_the_cent": sum(d == 0 for d in diffs),
        "accounts_differing": sum(d != 0 for d in diffs),
        "max_abs_difference_cents": max((abs(d) for d in diffs), default=0),
        "all_differences_are_per_line_rounding": all(
            r["difference_cents"] == r["per_line_rounding_cents"] for r in rows
        ),
        "meterwork_total_cents": sum(r["meterwork_invoice_cents"] for r in rows),
        "stripe_total_cents": sum(r["stripe_invoice_cents"] for r in rows),
    }


def run(stripe, output, accounts=48, now=None):
    cases = from_bundle() + generated(accounts)
    run_id = "mw-" + digest([c["statements"] for c in cases])[:10]
    product = stripe(
        "POST", "/products", {"name": "Meterwork API usage", "metadata": {"run": run_id}}, run_id + ":p"
    )
    price_ids = {}
    for pid, _, micro in PRICES:
        price_ids[pid] = stripe(
            "POST",
            "/prices",
            {
                "product": product["id"],
                "currency": "usd",
                "unit_amount_decimal": unit_amount_decimal(micro),
                "metadata": {"meterwork_price": pid},
            },
            f"{run_id}:{pid}",
        )["id"]
    rows = [account_row(c, *bill(stripe, c, price_ids, run_id)) for c in cases]
    result = {
        "generated_at": (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "run": run_id,
        "month": MONTH,
        "stripe": {
            "mode": "test (claimable sandbox, no account, no money)",
            "product": product["id"],
            "prices": {
                pid: {"id": price_ids[pid], "unit_amount_decimal_cents": unit_amount_decimal(m)}
                for pid, _, m in PRICES
            },
            "api_calls": getattr(stripe, "calls", None),
        },
        "policy": {
            "meterwork": "integer microUSD per event; round half-up once at the statement total",
            "stripe": "quantity x unit_amount_decimal per invoice line; each line rounded half-up",
        },
        "summary": summarize(rows),
        "accounts": rows,
    }
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    Path(output).write_text(json.dumps(result, indent=1, sort_keys=False) + "\n")
    return result


# ---------- offline verifier ----------


def verify(path):
    """Recompute every Meterwork statement from its source rows and every Stripe cent from its line data."""
    r = json.loads(Path(path).read_text())
    problems = []
    for row in r["accounts"]:
        a = row["customer"]
        src = row["source"]
        for rev, doc in zip(row["meterwork"], row["stripe"], strict=True):
            again = rate(
                src["events"],
                src["prices"],
                tenant_id=row["account"],
                month=r["month"],
                known_at=rev["known_at"],
            )
            if (again["amount_microusd"], again["total_units"]) != (
                rev["amount_microusd"],
                rev["total_units"],
            ):
                problems.append(f"{a} r{rev['revision']}: statement does not rerate from its source rows")
            if rev["invoice_cents"] != half_up_cents(rev["amount_microusd"]):
                problems.append(f"{a} r{rev['revision']}: invoice cents break the rounding policy")
            billed = {line["price_version"]: line["quantity"] for line in doc["lines"]}
            if billed != {v: q for v, q in rev["units_by_version"].items() if q}:
                problems.append(f"{a} r{rev['revision']}: Stripe quantities differ from Meterwork units")
            for line in doc["lines"]:
                exact = Decimal(line["quantity"]) * Decimal(line["unit_amount_decimal"])
                if line["amount"] != int(exact.to_integral_value(rounding="ROUND_HALF_UP")):
                    problems.append(
                        f"{a} r{rev['revision']} {line['price_version']}: Stripe line is not half-up"
                    )
            if doc["total"] != sum(line["amount"] for line in doc["lines"]):
                problems.append(f"{a} r{rev['revision']}: Stripe total is not the sum of its lines")
        for older, newer in zip(row["stripe"], row["stripe"][1:]):
            if newer["from_invoice"] != older["invoice"] or older["status"] != "void":
                problems.append(f"{a}: revision chain broken at r{newer['revision']}")
        line_cents = sum(line["amount"] for line in row["stripe"][-1]["lines"])
        if (
            row["stripe_invoice_cents"] != line_cents
            or row["difference_cents"] != line_cents - row["meterwork_invoice_cents"]
        ):
            problems.append(f"{a}: difference does not follow from the lines")
        if row["per_line_rounding_cents"] != row["difference_cents"]:
            problems.append(f"{a}: difference is not explained by per-line rounding")
    expected = summarize(r["accounts"])
    for k, v in expected.items():
        if r["summary"].get(k) != v:
            problems.append(f"summary.{k}: published {r['summary'].get(k)!r}, rows give {v!r}")
    return problems


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("run")
    a.add_argument("--output", required=True)
    a.add_argument("--accounts", type=int, default=48)
    b = sub.add_parser("verify")
    b.add_argument("path")
    args = p.parse_args(argv)
    if args.cmd == "run":
        key = os.environ.get("STRIPE_API_KEY", "")
        if "_test_" not in key:
            sys.exit("Set STRIPE_API_KEY to a Stripe test-mode key (sk_test_, rk_test_ or rkcs_test_).")
        s = run(Stripe(key), args.output, args.accounts)["summary"]
        print(json.dumps(s, indent=1))
        return 0 if s["all_differences_are_per_line_rounding"] else 1
    problems = verify(args.path)
    print(
        "\n".join(problems)
        or "stripe reconciliation: every statement rerates and every Stripe cent is explained"
    )
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
