# Model-based billing test

[tests/test_billing_model.py](../tests/test_billing_model.py) does not test one scenario at a time. [Hypothesis](https://hypothesis.readthedocs.io/en/latest/stateful.html) generates random sequences of operations and runs them against PostgreSQL. After every step it checks the real system against a small reference model written separately from the rating engine.

## What it does

**Operations** (Hypothesis picks the order and the values):

- send one usage event, or one correction;
- send a correction of a stored correction under a new identity, which must be refused (only an original can be corrected);
- send a batch of up to 6 random events and corrections, valid or not;
- send a valid batch: new originals, each followed in the same batch by a correction that takes back part of it;
- retry the last accepted request exactly, one event at a time or as a batch;
- add a price version (through the admin tool, as in production);
- publish the October statement.

Usage and statements go through the restricted runtime login the HTTP API uses. The values sit on the edges where off-by-one bugs live: the first and last second of the month, one second either side of the 15 October price change, and small pools of event ids so identities collide often.

**The reference model** (about 60 lines) encodes the documented rules only:

- an identity seen before is a duplicate if the content matches and a conflict if not;
- a correction needs an existing original in the same source, at the same time, and cannot push its balance below zero;
- 500 events per account;
- each line is priced at the latest price that started at or before the usage time;
- a statement covers one UTC month, half-open.

It does not call `billing.rate`.

**Refusals are checked by rule, not only by type.** When the model refuses a step, the store must refuse it with the same exception type and the same rule in its message. A store that refused a correction of a correction as "negative usage" instead of "no original" would fail.

**After every step**, three invariants must hold:

1. The stored ledger equals the model's, event by event.
2. The duplicate counter equals the number of duplicates the model expects.
3. Every statement published so far is still stored with its revision, content hash and amount.

Each publish must also return the model's total units, amount and line count. An unchanged ledger must reuse its revision; a changed one must get the next revision.

When a sequence breaks a rule, Hypothesis shrinks it to the shortest sequence that still fails.

## What one run covers

40 sequences of up to 25 steps, about 40 s, on every push in CI. One local run (1 January 2027) took these paths:

| Path | Steps |
|---|---|
| Batch stored | 101 |
| Batch refused (conflict, missing original, wrong time, negative balance) | 72 |
| Single event stored | 103 |
| Single event refused (of which a correction of a correction: 58) | 353 |
| Exact retry, all duplicates | 15 |
| Price stored / refused | 22 / 39 |
| Statement, new revision / reused | 70 / 242 |

The counts change from run to run; `pytest -s tests/test_billing_model.py` prints them.

## Seeded faults

Each fault was applied to a copy of the repository, one at a time, and the model test alone was run against PostgreSQL (1 January 2027, 40 sequences of up to 25 steps). It failed on all 9. The last column is the shortest failing sequence Hypothesis reported, counting operations, not invariant checks.

| Seeded bug | File | Caught | Shortest failing sequence |
|---|---|---|---|
| A price applies one instant late (`<` for `<=`) | `billing.py` | yes | 3: batch, price change, publish |
| The first instant of the next month is billed in this month (`<= end`) | `billing.py` | yes | 2: batch, publish |
| A correction may take usage below zero | `store.py` | yes | 2: event, correction |
| A correction's time is not checked against its original | `store.py` | yes | 3: event, batch, correction |
| A correction of a correction is accepted | `store.py` | yes | 2: batch, correction of a correction |
| The same identity with different content is accepted | `store.py` | yes | 2: event, event |
| Publishing an unchanged statement creates a new revision | `store.py` | yes | 2: publish, publish |
| The API role counts one duplicate per batch, not one per event | `runtime_store.py` | yes | 2: batch, exact retry |
| A batch commits event by event, so a bad event leaves earlier ones stored | `store.py` | yes | 1: batch |

The correction-of-a-correction bug was missed by the first version of this test: the model refused those steps for a different reason first (the identity pool was used up), so the path never ran. The test now sends them under a fresh identity and checks that every refusal comes from the same rule as the model's; it takes that path about 58 times per run.

## Limits

- The account cap (500 events) is too far away for 25-step sequences; [tests/test_batch.py](../tests/test_batch.py) covers it directly.
- One month and one tenant per sequence. Tenant isolation is tested separately.
