"""Model-based test: random sequences of API operations against PostgreSQL, checked against a reference model.

Hypothesis drives single events, batches, corrections, retries, identity reuse, price changes and statement
publication through the restricted runtime login (prices through the admin tool, as in production). After every
step the real ledger, duplicate counter and statements must equal a small pure-Python model written from the
documented rules, not from billing.rate. When a sequence breaks a rule, Hypothesis shrinks it to the shortest
sequence that still fails.
"""

import os
from collections import Counter
from datetime import UTC, datetime

import psycopg
import pytest
from hypothesis import HealthCheck, settings
from hypothesis import event as label
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)
from psycopg.conninfo import make_conninfo

from bootstrap_runtime import bootstrap
from runtime_store import RuntimeStore
from store import Capacity, Conflict, Store

RUNTIME_PASSWORD = "ci-runtime-disposable-only-20261113"
EXAMPLES = int(os.environ.get("METER_MODEL_EXAMPLES", "40"))
MONTH = "2026-10"
MONTH_START, MONTH_END = datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC)
# Instants on and next to the month edges and the default price change (15 October), where off-by-one bugs live.
MOMENTS = [
    datetime(2026, 9, 30, 23, 59, 59, tzinfo=UTC),
    datetime(2026, 10, 1, tzinfo=UTC),
    datetime(2026, 10, 9, 12, tzinfo=UTC),
    datetime(2026, 10, 14, 23, 59, 59, tzinfo=UTC),
    datetime(2026, 10, 15, tzinfo=UTC),
    datetime(2026, 10, 22, 6, tzinfo=UTC),
    datetime(2026, 10, 31, 23, 59, 59, tzinfo=UTC),
    datetime(2026, 11, 1, tzinfo=UTC),
]
PRICE_STARTS = [
    datetime(2026, 10, 9, 12, tzinfo=UTC),
    datetime(2026, 10, 15, tzinfo=UTC),
    datetime(2026, 10, 20, tzinfo=UTC),
]
SOURCES = ["api", "batch-job"]
# Small identity pools, so corrections usually find an original and identities collide often.
EVENT_IDS = [f"e{n}" for n in range(3)]
CORRECTION_IDS = [f"c{n}" for n in range(3)]


OUTCOMES = Counter()


def event(name):
    """Label the path a step took, so a run shows it reached refusals, conflicts and reused revisions."""
    OUTCOMES[name] += 1
    label(name)


class Rejected(Exception):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


class Ledger:
    """The documented rules, independently: identity, idempotency, corrections, the 500 cap, pricing."""

    def __init__(self):
        self.events = {}  # (source, id) -> (occurred_at, units, correction_of)
        self.prices = {
            "standard-v1": (datetime(2026, 1, 1, tzinfo=UTC), 250),
            "standard-v2": (datetime(2026, 10, 15, tzinfo=UTC), 200),
        }

    def copy(self):
        clone = Ledger()
        clone.events, clone.prices = dict(self.events), dict(self.prices)
        return clone

    def record(self, source, event_id, occurred_at, units, correction_of):
        """Returns True for a duplicate; raises Rejected for what the store must refuse."""
        key, content = (source, event_id), (occurred_at, units, correction_of)
        if key in self.events:
            if self.events[key] != content:
                raise Rejected(Conflict, "Event identity reused with different content")
            return True
        if len(self.events) >= 500:
            raise Rejected(Capacity, "Sandbox usage limit")
        if correction_of is not None:
            original = self.events.get((source, correction_of))
            if original is None or original[2] is not None:
                raise Rejected(ValueError, "Correction requires an existing original")
            if original[0] != occurred_at:
                raise Rejected(ValueError, "Correction occurrence time must match original")
            balance = original[1] + sum(
                units for (s, _), (_, units, of) in self.events.items() if s == source and of == correction_of
            )
            if balance + units < 0:
                raise Rejected(ValueError, "Correction would create negative usage")
        elif units < 0:
            raise Rejected(ValueError, "Negative usage requires correction_of")
        self.events[key] = content
        return False

    def price_at(self, moment):
        return max(
            (
                (start, price_id, amount)
                for price_id, (start, amount) in self.prices.items()
                if start <= moment
            ),
        )

    def statement(self):
        lines = []
        for (source, event_id), (occurred_at, units, correction_of) in self.events.items():
            if MONTH_START <= occurred_at < MONTH_END:
                _, price_id, amount = self.price_at(occurred_at)
                lines.append((source, event_id, occurred_at, units, correction_of, price_id, units * amount))
        used = frozenset((p, *self.prices[p]) for p in {line[5] for line in lines})
        return {
            "key": (frozenset(lines), used),
            "lines": len(lines),
            "total_units": sum(line[3] for line in lines),
            "amount_microusd": sum(line[6] for line in lines),
        }


usage_events = st.fixed_dictionaries(
    {
        "source": st.sampled_from(SOURCES),
        "id": st.sampled_from(EVENT_IDS),
        "units": st.integers(1, 20),
        "at": st.sampled_from(MOMENTS),
    }
)
corrections = st.fixed_dictionaries(
    {
        "source": st.sampled_from(SOURCES),
        "id": st.sampled_from(CORRECTION_IDS),
        # Sometimes a correction ID: a correction of a correction must be refused as having no original.
        "of": st.sampled_from(EVENT_IDS + CORRECTION_IDS[:1]),
        "units": st.integers(-25, -1),
        # Usually the original's time, as a real correction would; sometimes another time, which must be refused.
        "same_time": st.booleans() | st.just(True),
        "at": st.sampled_from(MOMENTS),
    }
)


class BillingModel(RuleBasedStateMachine):
    admin = runtime = None  # set by the test

    def __init__(self):
        super().__init__()
        tenant, token = self.admin.create_tenant()
        self.tenant_id = tenant["id"]
        self.api = self.runtime.scoped(token)
        self.model = Ledger()
        self.duplicates = 0
        self.published = {}  # statement content key -> revision
        self.documents = {}  # statement id -> (revision, content_sha256, amount)
        self.last_accepted = None  # the last request the store accepted, for the retry rule
        self.price_attempts = 0
        self.fresh = 0

    def teardown(self):
        with self.admin.admin() as conn:
            conn.execute("DELETE FROM tenants WHERE id=%s", (self.tenant_id,))

    def body(self, spec, ledger):
        if "of" not in spec:
            return {
                "id": spec["id"],
                "source": spec["source"],
                "occurred_at": spec["at"],
                "units": spec["units"],
            }
        original = ledger.events.get((spec["source"], spec["of"]))
        at = original[0] if spec["same_time"] and original else spec["at"]
        return {
            "id": spec["id"],
            "source": spec["source"],
            "occurred_at": at,
            "units": spec["units"],
            "correction_of": spec["of"],
        }

    @staticmethod
    def expect(ledger, body):
        return ledger.record(
            body["source"], body["id"], body["occurred_at"], body["units"], body.get("correction_of")
        )

    def single(self, spec):
        body = self.body(spec, self.model)
        target = self.model.events.get((body["source"], body.get("correction_of")))
        if target is not None and target[2] is not None:
            event("correction of a correction")
        try:
            duplicate = self.expect(self.model, body)
        except Rejected as rejected:
            event(f"single refused: {rejected}")
            with pytest.raises(rejected.kind) as raised:
                self.api.ingest_usage(self.tenant_id, body)
            # The same rule must refuse it, not just the same exception type.
            assert type(raised.value) is rejected.kind, (raised.value, rejected)
            assert str(rejected) in str(raised.value), (raised.value, rejected)
            return
        event("single duplicate" if duplicate else "single stored")
        result = self.api.ingest_usage(self.tenant_id, body)
        assert result["duplicate"] is duplicate
        self.duplicates += duplicate
        self.last_accepted = [body]

    @rule(spec=usage_events)
    def send_event(self, spec):
        self.single(spec)

    @rule(spec=corrections)
    def send_correction(self, spec):
        self.single(spec)

    @precondition(lambda self: any(of is not None for _, _, of in self.model.events.values()))
    @rule(data=st.data(), units=st.integers(-25, 25).filter(bool))
    def correct_a_correction(self, data, units):
        """A correction that points at another correction, under a fresh identity, so the identity rule
        cannot refuse it first. Only an original can be corrected."""
        targets = sorted(k for k, (_, _, of) in self.model.events.items() if of is not None)
        source, target = data.draw(st.sampled_from(targets))
        self.fresh += 1
        self.single(
            {
                "source": source,
                "id": f"x{self.fresh}",
                "of": target,
                "units": units,
                "same_time": True,
                "at": MOMENTS[0],
            }
        )

    @rule(specs=st.lists(usage_events | corrections, min_size=1, max_size=6))
    def send_batch(self, specs):
        working = self.model.copy()
        bodies, flags = [], []
        failure = None
        for position, spec in enumerate(specs):
            body = self.body(spec, working)
            bodies.append(body)
            try:
                flags.append(self.expect(working, body))
            except Rejected as rejected:
                failure = (position, rejected)
                break
        if failure:
            bodies += [self.body(spec, working) for spec in specs[len(bodies) :]]
            position, rejected = failure
            event(f"batch refused: {rejected}")
            with pytest.raises(rejected.kind) as raised:
                self.api.ingest_usage_batch(self.tenant_id, bodies)
            assert type(raised.value) is rejected.kind, (raised.value, rejected)
            assert str(raised.value).startswith(f"events[{position}]: ")
            assert str(rejected) in str(raised.value), (raised.value, rejected)
            return  # nothing stored: the model keeps its previous state
        event("batch stored" + (" with duplicates" if any(flags) else ""))
        result = self.api.ingest_usage_batch(self.tenant_id, bodies)
        assert [r["duplicate"] for r in result["results"]] == flags
        self.model = working
        self.duplicates += sum(flags)
        self.last_accepted = bodies

    @rule(
        pairs=st.lists(
            st.tuples(st.sampled_from(MOMENTS), st.integers(1, 50), st.integers(0, 50)),
            min_size=1,
            max_size=5,
        )
    )
    def send_valid_batch(self, pairs):
        """New originals, each followed in the same batch by a correction that takes back part of it."""
        specs = []
        for at, units, refund in pairs:
            self.fresh += 1
            original = {"source": "batch-job", "id": f"f{self.fresh}", "units": units, "at": at}
            specs.append(original)
            if refund:
                specs.append(
                    {
                        "source": "batch-job",
                        "id": f"f{self.fresh}-r",
                        "of": original["id"],
                        "units": -min(refund, units),
                        "same_time": True,
                        "at": at,
                    }
                )
        self.send_batch(specs)

    @precondition(lambda self: self.last_accepted is not None)
    @rule(as_batch=st.booleans())
    def retry_last_request(self, as_batch):
        """A client that lost the response sends the same request again: every event is a duplicate."""
        bodies = self.last_accepted
        before = dict(self.model.events)
        if as_batch:
            result = self.api.ingest_usage_batch(self.tenant_id, bodies)
            assert (result["accepted"], result["duplicates"]) == (0, len(bodies))
        else:
            for body in bodies:
                assert self.api.ingest_usage(self.tenant_id, body)["duplicate"] is True
        event("retry: all duplicates")
        self.duplicates += len(bodies)
        assert self.model.events == before

    @precondition(lambda self: self.price_attempts < 3)
    @rule(
        price_id=st.sampled_from(["p1", "p2", "p3"]),
        start=st.sampled_from(PRICE_STARTS),
        amount=st.integers(0, 900),
    )
    def change_price(self, price_id, start, amount):
        self.price_attempts += 1
        existing = self.model.prices.get(price_id)
        boundary_taken = any(s == start for s, _ in self.model.prices.values())
        if existing is not None and existing != (start, amount):
            event("price refused: identity reused")
            with pytest.raises(Conflict, match="Price identity reused"):
                self.admin.provision_price(
                    self.tenant_id, price_id=price_id, effective_from=start, unit_price_microusd=amount
                )
        elif existing is None and boundary_taken:
            event("price refused: boundary taken")
            with pytest.raises(Conflict, match="Price effective boundary already exists"):
                self.admin.provision_price(
                    self.tenant_id, price_id=price_id, effective_from=start, unit_price_microusd=amount
                )
        else:
            event("price stored")
            self.admin.provision_price(
                self.tenant_id, price_id=price_id, effective_from=start, unit_price_microusd=amount
            )
            self.model.prices[price_id] = (start, amount)

    @rule()
    def publish(self):
        expected = self.model.statement()
        revision = self.published.get(expected["key"], len(self.published) + 1)
        event("statement reused" if expected["key"] in self.published else "statement new revision")
        document = self.api.publish(self.tenant_id, MONTH)
        assert document["revision"] == revision, (
            "a changed statement is a new revision; an unchanged one is reused"
        )
        assert document["total_units"] == expected["total_units"]
        assert document["amount_microusd"] == expected["amount_microusd"]
        assert len(document["lines"]) == expected["lines"]
        self.published[expected["key"]] = revision
        self.documents[document["id"]] = (revision, document["content_sha256"], document["amount_microusd"])

    @invariant()
    def ledger_matches_the_model(self):
        rows = self.admin.snapshot(self.tenant_id)[0]
        stored = {(r["source"], r["id"]): (r["occurred_at"], r["units"], r["correction_of"]) for r in rows}
        assert stored == self.model.events

    @invariant()
    def duplicates_are_counted_once_each(self):
        assert self.admin.describe(self.tenant_id)["duplicate_events"] == self.duplicates

    @invariant()
    def published_statements_never_change(self):
        statements = self.admin.snapshot(self.tenant_id)[3]
        stored = {s["id"]: (s["revision"], s["content_sha256"], s["amount_microusd"]) for s in statements}
        assert stored == self.documents


@pytest.fixture(scope="module")
def stores():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.fail("TEST_DATABASE_URL is required: integration tests must run against PostgreSQL")
    with psycopg.connect(url) as conn:
        if not conn.execute("SELECT current_database()").fetchone()[0].endswith("_test"):
            pytest.fail("Integration database must end in _test; refusing to mutate it")
    admin = Store(url)
    bootstrap(admin.admin_url, RUNTIME_PASSWORD)
    return admin, RuntimeStore(make_conninfo(url, user="meter_api_runtime", password=RUNTIME_PASSWORD))


def test_random_operation_sequences_match_the_reference_model(stores):
    BillingModel.admin, BillingModel.runtime = stores
    OUTCOMES.clear()
    run_state_machine_as_test(
        BillingModel,
        settings=settings(
            max_examples=EXAMPLES,
            stateful_step_count=25,
            deadline=None,
            suppress_health_check=list(HealthCheck),
            database=None,
        ),
    )
    print("\n".join(f"{count:5d}  {name}" for name, count in sorted(OUTCOMES.items())))
