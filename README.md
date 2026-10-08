# tally

**Payment reconciliation engine: proves that the ledger, the payment gateway and the bank agree,
and turns every disagreement into a typed, aged, auditable break.**

Every payments business does this daily: orders are captured through a gateway, the gateway
settles them to the bank in net batches days later, payouts leave the bank account directly,
and somebody has to show that all three sets of books describe the same money. tally reads the
real formats (ledger CSV, gateway settlement report, **ISO 20022 camt.053** bank statement),
reconciles them in three legs, and runs the exception workflow on top: review queue, maker-checker
write-offs, manual matches and an audit trail.

On a synthetic month with an answer key, it reconciles **1,000,934 items in 9.5 s at 99.985% match
precision**. The ambiguity guard cuts wrong auto-matches **38x** versus greedy matching
([bench/RESULTS.md](bench/RESULTS.md)).

```mermaid
flowchart LR
    L[(Ledger CSV<br/>orders, payouts)] --> I
    P[(Gateway settlement CSV<br/>gross, MDR, GST, batch id)] --> I
    B[(Bank statement<br/>camt.053 XML)] --> I
    I[Ingest<br/>validate whole file, SHA-256 dedupe,<br/>COPY + ON CONFLICT DO NOTHING] --> DB[(PostgreSQL)]
    DB --> E{{Pure matching engine}}
    E -->|leg 1: exact order id| M1[ledger ↔ gateway]
    E -->|leg 2: settlement id, net = Σ gross − fees| M2[gateway batch ↔ bank credit]
    E -->|leg 3: end-to-end id, then fuzzy + Hungarian + ambiguity guard| M3[ledger payouts ↔ bank debits]
    M1 & M2 & M3 --> DB
    E -->|everything else| BR[Break queue<br/>typed, fingerprinted, aged]
    BR --> W[Workflow: review suggestions,<br/>maker-checker write-offs, manual match, audit]
```

## What it does

| Area | Implementation |
|---|---|
| **Formats** | camt.053 parser (namespace-agnostic, batch-booked entries split per transaction and checked to sum, pending entries skipped, `defusedxml` against entity bombs); strict CSV readers that reject a whole file and report every bad line. |
| **Money** | Integer minor units only, ISO 4217 exponents (INR 2, JPY 0, KWD 3); amounts with more precision than the currency allows are rejected, never rounded. |
| **Leg 1: ledger ↔ gateway** | Exact on normalised order id. Same id with a different amount → one `amount_mismatch` break (not two orphans); a re-used id → `duplicate`; gateway fee above contracted MDR → `fee_overcharge`. |
| **Leg 2: gateway ↔ bank** | Groups payments by settlement id, computes net (gross − MDR − GST), finds the bank credit carrying that id in its reference or narration. Keyless batch matching is subset-sum and is deliberately not attempted. |
| **Leg 3: ledger ↔ bank** | Exact on end-to-end id, then fuzzy: amount tolerance, business-day distance and narration similarity (rapidfuzz). Candidates come from currency/direction blocks, amount buckets and a date bisect. Each connected component is solved as an assignment problem (Hungarian, scipy). |
| **Ambiguity guard** | For each chosen pair the solver re-runs with that pair forbidden. If another assignment matching as many pairs comes within 0.03, those pairs go to `needs_review` with the suggestion attached (one-click accept). Wrong auto-matches fall 38x. |
| **Pending vs break** | Unmatched items younger than the settlement window (3 business days) are pending, not exceptions. |
| **Incremental runs** | Each run works only on what is still open, per leg. Late-arriving statements auto-clear old breaks; resolved breaks are never re-raised (fingerprint = kind + sorted item ids). Re-running on unchanged data creates nothing. |
| **Invariants in the database** | `UNIQUE(item_id, leg)` (never reconciled twice), `UNIQUE(sha256)` (no double ingestion), partial unique index for one open break per problem, `CHECK amount > 0`. Runs are serialised with `pg_advisory_xact_lock`; 4 concurrent runs are tested. |
| **Workflow** | Typed break queue with aging buckets; write-offs over a limit go to `pending_approval` and must be approved by someone else (maker-checker); manual many-to-many matches must balance (net of fees on the settlement leg); un-match; every mutation writes an audit row in the same transaction. |

## Run it

```bash
make install        # uv venv + deps (Python 3.13)
make up             # PostgreSQL 17 on :5549
make test           # 42 tests, ~96% coverage (unit + API/Postgres integration)
make demo           # upload a synthetic month through the API, reconcile, work the queue
make api            # http://localhost:8092/docs
make bench-engine   # accuracy/speed vs answer key, three strategies, up to 1M items
make bench-e2e      # ingest + run through Postgres, 100k items
```

### API

| Method | Path | |
|---|---|---|
| POST | `/files/{ledger\|psp\|bank}` | upload a file (multipart); 409 if already ingested, 422 with line numbers if invalid |
| POST | `/runs` | reconcile as of a date → matches by rule, breaks opened, breaks auto-cleared, pending |
| GET | `/breaks?status=&kind=` · `/breaks/{id}` | queue, largest exposure first |
| POST | `/breaks/{id}/resolve` · `/approve` · `/accept-suggestion` | workflow (maker-checker on large write-offs) |
| POST | `/matches` · `/matches/{id}/unmatch` | manual match (must balance) and reversal |
| GET | `/summary` · `/audit` | match rate, exposure by break kind, aging; audit trail |

Mutations need an `X-Actor` header. In production that identity would come from SSO / the gateway.

## Layout

```
tally/matching/   engine.py (three legs) · exact.py · batch.py · fuzzy.py (candidates, Hungarian, guard)
tally/ingest/     camt053.py · camt053_writer.py · csvs.py
tally/service.py  ingest (COPY), runs, break sync, workflow     tally/api.py  FastAPI
tally/synth.py    synthetic month + answer key                  tally/evaluate.py  precision/recall
migrations/       Alembic                                       bench/  benchmarks + RESULTS.md
```

Design notes and the bugs the benchmarks caught: [docs/INTERVIEW.md](docs/INTERVIEW.md).
