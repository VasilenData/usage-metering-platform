# Reconciled against Stripe's invoice engine

**Question:** if Meterwork's statements were billed through Stripe, would Stripe charge the same amounts, and can every difference be explained?

[Script](../stripe_reconcile.py) · [Evidence, 28 Dec 2026](stripe/reconcile-2026-12-28.json) · [Tests](../tests/test_stripe_reconcile.py)

## Result (28 December 2026, Stripe sandbox, test mode)

50 accounts, 73 statement revisions for October 2026, billed as 73 Stripe invoices with 133 lines (458 API calls, 3.5 minutes).

| | Accounts |
|---|---:|
| Stripe's invoice total equals Meterwork's invoice amount to the cent | **40** |
| Differ by exactly 1 cent, explained by where each side rounds | 10 (5 up, 5 down) |
| Unexplained | **0** |

Across all 50 accounts both sides total **910,181 cents**. Every Stripe invoice quantity equals the units Meterwork rated for that price version.

- **Revisions map to Stripe's own revisions.** Revision 1 is a Stripe invoice. Each later Meterwork revision becomes a Stripe invoice revision (`from_invoice[action]=revision`): Stripe voids the earlier invoice and keeps it, the same way Meterwork keeps the earlier statement. 23 revisions, 23 voided originals, every chain intact.
- **The documented late correction reconciles.** Customer A from the [finance bridge](FINANCE_BRIDGE.md) (the real HTTP/PostgreSQL export): Stripe invoiced 3,450 cents, then the revision invoiced 3,300 cents and voided the first. Meterwork's bridge for the same change is -1,498,500 microUSD, which rounds to -150 cents. Customer B: 2,000 cents on both sides.
- **Why 10 accounts differ by a cent.** Meterwork rates in integer microUSD and rounds once, half-up, at the statement total. Stripe multiplies each line's quantity by a sub-cent unit price (0.025 and 0.02 cents) and rounds each line half-up. Example, `synthetic-01`: lines of 15,968.225 and 1,189.34 cents become 15,968 + 1,189 = 17,157 cents in Stripe; Meterwork rounds the exact 17,157.565 cents once, to 17,158. The verifier recomputes that per-line amount for every account and requires it to equal the observed difference.

## How it works

1. **Inputs.** The finance bundle exported by the HTTP/PostgreSQL exercise (2 accounts, one late correction and late usage) plus 48 seeded synthetic accounts rated by the same `billing.rate` engine the API uses: usage on both sides of the 15 Oct price change, and a second revision for 22 of them (16 with a correction, 16 with late usage, 10 with both).
2. **Stripe objects.** One product, one Stripe price per Meterwork price version (`standard-v1` 0.025 cents, `standard-v2` 0.02 cents per unit), one customer per account, one invoice line per price version with `quantity` = units. Stripe computes every amount.
3. **Revisions.** `statement_diff.compare_statements` classifies the change (late usage, correction, price change). The script creates a Stripe invoice revision, sets each line's new quantity and finalizes it.
4. **Read back.** Stripe's own line amounts, totals, statuses and revision links go into the evidence file next to Meterwork's statements and their source events.
5. **Verify offline.** `python stripe_reconcile.py verify docs/stripe/reconcile-2026-12-28.json` rerates every statement from its source rows, checks each Stripe line is half-up of quantity x unit price, checks totals, quantities and the revision chain, and recomputes the summary. It runs in CI as a pytest.

```sh
STRIPE_API_KEY=rk_test_... python stripe_reconcile.py run --output docs/stripe/reconcile-$(date +%F).json
python stripe_reconcile.py verify docs/stripe/reconcile-$(date +%F).json
```

## Limits

- Test mode only. No money moves, no payment methods, no customers' emails. Statements remain estimates.
- The sandbox is a Stripe claimable sandbox: no account and no registration, test keys only, expiring after 7 days. Its keys cannot use Billing Meters or credit notes, so usage is sent as invoice quantities per price version rather than as raw meter events, and corrections are invoice revisions rather than credit notes. With a full Stripe account the next step is streaming events to a Billing Meter and comparing meter summaries.
- Backdated price changes (`price_change` in the bridge) are refused with a clear error; they are not mapped to Stripe yet.
- One month (October 2026) and synthetic workloads apart from the finance bundle. Stripe object IDs in the evidence stop resolving when the sandbox expires; the evidence keeps Stripe's responses.
- AI-assisted build and review.
