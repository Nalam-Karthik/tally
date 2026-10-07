"""Benchmarks the matching engine and the full Postgres path on synthetic data with an answer key.

python bench/bench.py engine     # accuracy + throughput of the pure engine, three strategies
python bench/bench.py e2e        # ingest files + run through Postgres
"""

import argparse
import json
import platform
import time
from datetime import date

from tally.evaluate import score
from tally.ingest.camt053 import parse_camt053
from tally.ingest.csvs import parse_ledger, parse_psp_report
from tally.matching.config import MatchConfig
from tally.matching.engine import reconcile
from tally.synth import generate

STRATEGIES = {
    "greedy": {"assignment": "greedy", "ambiguity_margin": 0.0},
    "optimal": {"assignment": "optimal", "ambiguity_margin": 0.0},
    "optimal+guard": {"assignment": "optimal", "ambiguity_margin": 0.03},
}


def load(ds):
    started = time.perf_counter()
    items = (
        parse_ledger(ds.ledger_csv)
        + parse_psp_report(ds.psp_csv)
        + [i for s in parse_camt053(ds.camt053) for i in s.items]
    )
    return items, time.perf_counter() - started


def engine(sizes: list[int]) -> list[dict]:
    rows = []
    for n_orders in sizes:
        ds = generate(n_orders=n_orders, n_payouts=n_orders // 4, seed=42, days=28)
        items, parse_s = load(ds)
        for name, opts in STRATEGIES.items():
            started = time.perf_counter()
            result = reconcile(items, MatchConfig(as_of=ds.as_of, **opts))
            elapsed = time.perf_counter() - started
            sc = score(result, ds)
            rows.append(
                {
                    "items": len(items),
                    "strategy": name,
                    "seconds": round(elapsed, 3),
                    "items_per_s": int(len(items) / elapsed),
                    "parse_s": round(parse_s, 2),
                    "match_precision": round(sc.match_precision, 5),
                    "match_recall": round(sc.match_recall, 5),
                    "wrong_matches": sc.wrong_matches,
                    "review_items": sc.review_items,
                    "break_precision": round(sc.break_precision, 4),
                    "break_recall": round(sc.break_recall, 4),
                }
            )
            print(json.dumps(rows[-1]), flush=True)
    return rows


def e2e(n_orders: int) -> dict:
    from sqlalchemy import text

    from tally import service
    from tally.db import engine as db_engine
    from tally.db import session_scope

    with db_engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE audit_log, break_items, breaks, match_items, matches, runs, items, "
                "source_files RESTART IDENTITY CASCADE"
            )
        )
    ds = generate(n_orders=n_orders, n_payouts=n_orders // 4, seed=42)
    timings = {}
    started = time.perf_counter()
    for kind, data in (("ledger", ds.ledger_csv), ("psp", ds.psp_csv), ("bank", ds.camt053)):
        with session_scope() as s:
            service.ingest(s, kind, kind, data, "bench")
    timings["ingest_s"] = round(time.perf_counter() - started, 2)
    started = time.perf_counter()
    with session_scope() as s:
        first = service.run_reconciliation(s, ds.as_of, "bench")
    timings["first_run_s"] = round(time.perf_counter() - started, 2)
    started = time.perf_counter()
    with session_scope() as s:
        second = service.run_reconciliation(s, ds.as_of, "bench")
    timings["rerun_s"] = round(time.perf_counter() - started, 2)
    out = {
        "items": first["items"],
        **timings,
        "matches": first["new_matches"],
        "breaks_opened": first["breaks_opened"],
        "rerun_new_matches": second["new_matches"],
        "rerun_breaks_opened": second["breaks_opened"],
    }
    print(json.dumps(out), flush=True)
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["engine", "e2e"])
    parser.add_argument("--sizes", default="4000,40000,200000")
    parser.add_argument("--orders", type=int, default=40000)
    args = parser.parse_args()
    print(f"# {date.today()} {platform.machine()} {platform.python_implementation()} {platform.python_version()}")
    if args.mode == "engine":
        engine([int(s) for s in args.sizes.split(",")])
    else:
        e2e(args.orders)
