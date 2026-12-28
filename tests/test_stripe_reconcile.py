import json
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal

import pytest

import stripe_reconcile as sr
from finance_export import invoice_rounding
from statement_diff import compare_statements


class FakeStripe:
    """The subset of Stripe the reconciliation uses, with Stripe's observed per-line half-up rounding."""

    def __init__(self, rounding=ROUND_HALF_UP):
        self.rounding, self.objects, self.pending, self.calls, self.n = rounding, {}, [], 0, 0

    def new(self, prefix, **fields):
        self.n += 1
        obj = {"id": f"{prefix}_{self.n}", **fields}
        self.objects[obj["id"]] = obj
        return obj

    def amount(self, line):
        exact = Decimal(line["quantity"]) * Decimal(line["pricing"]["unit_amount_decimal"])
        return int(exact.to_integral_value(rounding=self.rounding))

    def total(self, inv):
        for line in inv["lines"]:
            line["amount"] = self.amount(line)
        inv["total"] = sum(line["amount"] for line in inv["lines"])

    def __call__(self, method, path, params=None, key=None):
        self.calls += 1
        p = params or {}
        parts = path.strip("/").split("/")
        if method == "POST" and parts == ["products"]:
            return self.new("prod", **p)
        if method == "POST" and parts == ["prices"]:
            return self.new("price", **p)
        if method == "POST" and parts == ["customers"]:
            return self.new("cus", **p)
        if method == "POST" and parts == ["invoiceitems"]:
            price = self.objects[p["pricing"]["price"]]
            line = self.new(
                "il",
                quantity=p["quantity"],
                metadata=p["metadata"],
                pricing={"unit_amount_decimal": price["unit_amount_decimal"]},
            )
            if "invoice" in p:
                self.objects[p["invoice"]]["lines"].append(line)
            else:
                self.pending.append((p["customer"], line))
            return line
        if method == "POST" and parts == ["invoices"]:
            if "from_invoice" in p:
                assert "metadata" not in p, "Stripe refuses metadata together with from_invoice"
                old = self.objects[p["from_invoice"]["invoice"]]
                copies = [self.new("il", **{k: v for k, v in x.items() if k != "id"}) for x in old["lines"]]
                return self.new("in", status="draft", lines=copies, from_invoice=p["from_invoice"], total=0)
            mine = [line for c, line in self.pending if c == p["customer"]]
            self.pending = [(c, line) for c, line in self.pending if c != p["customer"]]
            return self.new("in", status="draft", lines=mine, from_invoice=None, total=0)
        if method == "POST" and len(parts) == 2 and parts[0] == "invoices":
            assert "from_invoice" not in p
            self.objects[parts[1]].update(p)
            return self.objects[parts[1]]
        if method == "POST" and len(parts) == 3 and parts[2] == "finalize":
            inv = self.objects[parts[1]]
            self.total(inv)
            inv["status"] = "open"
            if inv["from_invoice"]:
                self.objects[inv["from_invoice"]["invoice"]]["status"] = "void"
            return dict(inv)
        if method == "POST" and len(parts) == 4 and parts[2] == "lines":
            line = self.objects[parts[3]]
            line.update(p)
            return line
        if method == "GET" and len(parts) == 3 and parts[2] == "lines":
            return {"data": [dict(x, amount=self.amount(x)) for x in self.objects[parts[1]]["lines"]]}
        if method == "GET" and parts[0] == "invoices":
            return self.objects[parts[1]]
        raise AssertionError(f"unexpected call {method} {path}")


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    out = tmp_path_factory.mktemp("stripe") / "reconcile.json"
    return sr.run(FakeStripe(), out, accounts=12), out


def test_rounding_matches_the_finance_export_policy():
    for amount in [
        0,
        1,
        4_999,
        5_000,
        5_001,
        14_999,
        15_000,
        34_501_750,
        33_003_250,
        19_999_800,
        10**12 + 5_000,
    ]:
        assert sr.half_up_cents(amount) == invoice_rounding(amount)["invoice_cents"]
    assert sr.half_up_cents(-15_000) == -2  # symmetric for credits


def test_unit_prices_are_written_in_cents_without_float_error():
    assert [sr.unit_amount_decimal(m) for m in (250, 200, 1, 10_000, 12_345)] == [
        "0.025",
        "0.02",
        "0.0001",
        "1",
        "1.2345",
    ]


def test_synthetic_workload_is_seeded_and_spans_the_price_change():
    a, b = sr.generated(20), sr.generated(20)
    assert sr.digest([c["statements"] for c in a]) == sr.digest([c["statements"] for c in b])
    versions = {v for c in a for d in c["statements"] for v in sr.units_by_version(d)}
    assert versions == {"standard-v1", "standard-v2"}
    revised = [c for c in a if len(c["statements"]) == 2]
    assert revised, "some accounts need a second revision"
    for c in revised:  # every second revision is a valid, conserved forward bridge
        bridge = compare_statements(*c["statements"])
        assert bridge["summary"]["late_usage"]["lines"] + bridge["summary"]["usage_correction"]["lines"] >= 1


def test_bundle_accounts_carry_the_documented_finance_bridge():
    a, b = sr.from_bundle()
    assert (a["customer"], [d["amount_microusd"] for d in a["statements"]]) == (
        "customer_a",
        [34_501_750, 33_003_250],
    )
    assert (b["customer"], [d["amount_microusd"] for d in b["statements"]]) == ("customer_b", [19_999_800])


def test_each_revision_becomes_a_stripe_invoice_revision_and_voids_the_old_one(result):
    r, _ = result
    a = next(row for row in r["accounts"] if row["customer"] == "customer_a")
    assert [d["total"] for d in a["stripe"]] == [3450, 3300]
    assert a["stripe"][1]["from_invoice"] == a["stripe"][0]["invoice"] and a["stripe"][0]["status"] == "void"
    assert a["bridges"][0]["delta_amount_microusd"] == -1_498_500
    assert a["difference_cents"] == 0


def test_every_cent_is_explained_and_the_file_verifies(result):
    r, out = result
    s = r["summary"]
    assert s["accounts"] == 14 and s["from_finance_bundle"] == 2
    assert s["all_differences_are_per_line_rounding"]
    assert (
        s["stripe_invoice_revisions"]
        == s["superseded_invoices_void"]
        == s["meterwork_statement_revisions"] - 14
    )
    assert sr.verify(out) == []


def test_verifier_catches_an_edited_stripe_amount(result, tmp_path):
    r, _ = result
    bad = json.loads(json.dumps(r))
    bad["accounts"][0]["stripe"][-1]["lines"][0]["amount"] += 1
    p = tmp_path / "bad.json"
    p.write_text(json.dumps(bad))
    problems = sr.verify(p)
    assert any("not half-up" in x for x in problems) and any("sum of its lines" in x for x in problems)


def test_verifier_catches_a_statement_that_does_not_rerate(result, tmp_path):
    r, _ = result
    bad = json.loads(json.dumps(r))
    bad["accounts"][3]["source"]["events"][0]["units"] += 1
    p = tmp_path / "bad.json"
    p.write_text(json.dumps(bad))
    assert any("does not rerate" in x for x in sr.verify(p))


def test_verifier_catches_units_billed_twice(result, tmp_path):
    r, _ = result
    bad = json.loads(json.dumps(r))
    bad["accounts"][2]["stripe"][-1]["lines"][0]["quantity"] *= 2
    p = tmp_path / "bad.json"
    p.write_text(json.dumps(bad))
    assert any("quantities differ" in x for x in sr.verify(p))


def test_a_stripe_that_rounds_differently_is_caught(tmp_path):
    """Banker's rounding would move some lines by a cent; the verifier must notice, not absorb it."""
    out = tmp_path / "even.json"
    sr.run(FakeStripe(rounding=ROUND_HALF_EVEN), out, accounts=40)
    assert any("not half-up" in x for x in sr.verify(out))


def test_backdated_price_changes_are_refused_until_mapped():
    case = sr.generated(1)[0]
    doc = case["statements"][0]
    repriced = [
        dict(p, unit_price_microusd=p["unit_price_microusd"] + 1, recorded_at=sr.SECOND_CUTOFF)
        for p in case["prices"]
    ]
    second = dict(
        sr.rate(
            case["events"],
            [
                *case["prices"],
                *[
                    dict(
                        p,
                        id=p["id"] + "b",
                        effective_from=p["effective_from"].replace("00:00:00", "00:00:01"),
                    )
                    for p in repriced
                ],
            ],
            tenant_id=case["account"],
            month=sr.MONTH,
            known_at=sr.SECOND_CUTOFF,
        ),
        id="x-r2",
        revision=2,
        created_at=sr.SECOND_CUTOFF,
        known_at=sr.SECOND_CUTOFF,
    )
    case["statements"] = [doc, second]
    stripe = FakeStripe()
    ids = {
        pid: stripe("POST", "/prices", {"unit_amount_decimal": "0.025"})["id"]
        for pid in ("standard-v1", "standard-v2", "standard-v1b", "standard-v2b")
    }
    with pytest.raises(NotImplementedError):
        sr.bill(stripe, case, ids, "t")


def test_committed_stripe_evidence_still_verifies():
    """The live sandbox run (docs/stripe/) must keep passing the offline verifier as the code changes."""
    runs = sorted((sr.ROOT / "docs" / "stripe").glob("reconcile-*.json"))
    assert runs, "no committed Stripe reconciliation evidence"
    assert sr.verify(runs[-1]) == []
