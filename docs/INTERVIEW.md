# tally — interview notes

## 30-second pitch
Every payments company runs reconciliation: proving that what our ledger says happened is what
the payment gateway and the bank say happened. tally ingests the three sources in their real
formats (ledger CSV, gateway settlement report, ISO 20022 camt.053 bank statement), matches them
in three legs, and turns everything that doesn't match into a typed, aged break queue with
maker-checker write-offs and a full audit trail. On a synthetic month with an answer key it
reconciles 1M items in ~10 s with 99.985% match precision.

## The three legs
1. **ledger ↔ gateway** by order id (exact). Same id + different amount becomes ONE
   `amount_mismatch` break, not two orphans. A reused id on one side is a `duplicate`.
2. **gateway ↔ bank**: the gateway pays out many payments as one net credit (gross − MDR − GST).
   Grouped by settlement id, which the bank carries in the narration. Without the key this is
   subset-sum (NP-hard), so I deliberately don't attempt keyless batch matching.
3. **ledger ↔ bank** for payouts: exact on end-to-end id, then fuzzy on amount, business-day
   distance and narration similarity (rapidfuzz token-set ratio).

## The decision I'd talk about first: don't guess with money
Fuzzy candidates form a bipartite graph. I solve each connected component as an assignment
problem (Hungarian, `scipy.optimize.linear_sum_assignment`). The benchmark surprised me:
**optimal assignment alone was not more accurate than greedy** (998 vs 1,027 wrong matches at
500k items). Maximising total score just finds a different confident-looking wrong answer
when two payouts of the same amount go out on the same day with bulk-file narrations.

What helped was using the solver to detect ambiguity: for each chosen pair, forbid it and
re-solve; if another assignment matching as many pairs scores within 0.03 of the best, the
data can't distinguish them, so those pairs go to a `needs_review` break with the engine's
suggestion attached (accept in one click). Wrong matches dropped ~40x (2,804 → 73 at 1M) at
the cost of ~0.8% of items going to a human. For a finance team, a wrong auto-match is far
worse than a review item: it hides a real break and is trusted.

## Bugs the tests/benchmarks found (good stories)
- **Rerun churn at scale.** A second run over the same data raised 11 "new" breaks at 100k
  items (zero at 1k). Review groups were per connected component; once confident matches left a
  component, the same doubts regrouped and got new fingerprints. Fix: one review group per
  swap cycle (the alternating best/alternative path), which is stable. Now a regression test.
- **Fee and duplicate checks went blind on incremental runs**, because they only looked at items
  still unmatched. Fix: the exact stage receives already-matched ids as context.
- **Pruning made it worse.** To bound component size I kept only near-best edges per item. It
  hid exactly the near-tie competitors the ambiguity guard needs: wrong matches went up 5-15x.
  Removed it; the real cost was candidate generation, fixed with a date bisect per amount bucket
  (500k items: 52 s → 4 s).
- **psycopg3 returns rowcount = -1** for multi-row `INSERT ... ON CONFLICT DO NOTHING`; used
  `RETURNING` to count rows actually inserted.

## Correctness guarantees and where they live
| Guarantee | Mechanism |
|---|---|
| An item is reconciled at most once per leg | `UNIQUE (item_id, leg)` on `match_items` |
| Same file never loaded twice | `UNIQUE sha256` on `source_files` |
| Overlapping re-sent statement adds only new rows | natural-key ids + `ON CONFLICT DO NOTHING` |
| A bad file never half-loads | parse + validate whole file first; one transaction |
| Concurrent runs don't double-match | `pg_advisory_xact_lock` + the unique constraint as backstop (tested with 4 threads) |
| One open break per problem; resolved ones never re-raised | fingerprint (kind + sorted item ids), partial unique index `WHERE status <> 'resolved'` |
| Late data heals breaks | each run diffs derived breaks vs open ones → `auto_cleared` |
| Big write-offs need two people | `pending_approval` state; approver ≠ requester |
| No float money | integer minor units; ISO 4217 exponents; sub-paisa precision rejected, not rounded |
| Hostile XML | `defusedxml` (entity-expansion bomb test) |

## Likely questions
- **Why integer minor units, not Decimal everywhere?** Sums and equality checks on ints are exact
  and fast; Decimal is used only at the parsing boundary, where exponent comes from the currency.
- **Pending vs break?** An item only becomes a break once it is older than the settlement window
  (3 business days); T+1 gateway settlement is normal, not an exception.
- **Why is the engine a pure function?** Reproducible runs (same inputs → same output) and it
  can be benchmarked/tested on a million items with no database.
- **How would it scale further?** Partition runs by account and currency (legs never cross
  them), stream items instead of loading all, and move candidate generation to SQL
  (`amount, value_date` index) if memory became the limit.
- **What would you add for production?** Real authn/z instead of `X-Actor`, holiday calendars per
  rail, FX legs, multi-currency settlement, and alerting on break aging.
