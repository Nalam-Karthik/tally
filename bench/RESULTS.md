# tally benchmarks

Machine: Apple Silicon (arm64), CPython 3.13.5, PostgreSQL 17 in Docker. Date 2026-10-07.
Data: `tally.synth.generate(n_orders=N, n_payouts=N/4, seed=42)`, one 28-day month, with the
noise rates in `tally/synth.py` (missing/extra/mismatched/duplicate items, fee overcharges,
unsettled batches, bank charges, 45% of payouts with the end-to-end id stripped by the bank,
20% of those with bulk-file narrations, recurring same-amount contract payouts). Every number
below is scored against the generator's answer key. Raw output: `engine.jsonl`, `e2e.jsonl`.

## Matching quality and speed of the pure engine (`make bench-engine`)

| items | strategy | time | match precision | match recall | wrong matches | to review |
|---:|---|---:|---:|---:|---:|---:|
| 10,029 | greedy | 0.03 s | 99.779% | 99.779% | 11 | 0 |
| 10,029 | optimal | 0.03 s | 99.819% | 99.819% | 9 | 0 |
| 10,029 | **optimal + ambiguity guard** | 0.03 s | **100%** | 99.699% | **0** | 30 |
| 100,124 | greedy | 0.37 s | 99.763% | 99.732% | 118 | 0 |
| 100,124 | optimal | 0.38 s | 99.716% | 99.716% | 141 | 0 |
| 100,124 | **optimal + ambiguity guard** | 0.47 s | **99.996%** | 99.515% | **2** | 487 |
| 500,483 | greedy | 2.5 s | 99.586% | 99.535% | 1,027 | 0 |
| 500,483 | optimal | 3.0 s | 99.598% | 99.598% | 998 | 0 |
| 500,483 | **optimal + ambiguity guard** | 3.4 s | **99.990%** | 99.359% | **24** | 3,191 |
| 1,000,934 | greedy | 7.3 s | 99.435% | 99.380% | 2,804 | 0 |
| 1,000,934 | optimal | 7.5 s | 99.454% | 99.454% | 2,711 | 0 |
| 1,000,934 | **optimal + ambiguity guard** | 9.5 s | **99.985%** | 99.184% | **73** | 8,096 |

Reading it:
- Optimal assignment by itself is **not** meaningfully better than greedy. Its value is as an
  ambiguity detector: with the guard, wrong auto-matches fall **38x** at 1M items (2,804 → 73)
  in exchange for 0.8% of items going to a reviewer with a suggestion attached.
- Parsing the files (CSV + camt.053 XML) takes about as long as matching (8.3 s at 1M).

### Things tried and rejected
| Attempt | Result |
|---|---|
| Five global "round" recurring amounts in the generator | Unrealistic density (thousands of identical payouts per window), candidate generation went quadratic: 500k items took 52 s. Replaced with a contract pool that grows with volume. |
| Pruning candidate edges to near-best-per-item (slack 0.15, cap 4) | Bounded component size, but hid the near-tie competitors the guard needs: wrong matches 24 → 164-404 at 500k. Removed. |
| Date bisect inside each amount bucket for candidate generation | Kept: 100k items 2.3 s → 0.4 s. |

## Through PostgreSQL (`make bench-e2e`, 100,124 items)

| step | before | after |
|---|---:|---:|
| ingest 3 files (multi-row INSERT → COPY into a staging table + `INSERT … ON CONFLICT DO NOTHING`) | 17.5 s | **1.6 s** |
| first reconciliation run (49,470 matches; row-at-a-time → batched `INSERT … RETURNING`) | 45.1 s | **5.4 s** |
| re-run with nothing new | — | **1.4 s, 0 new matches, 0 new breaks** |

The re-run row is the important one: before the review-grouping fix it raised 11 "new" breaks
on unchanged data (see docs/INTERVIEW.md).
