"""Regression guard on matching quality against the synthetic answer key."""

from tally.evaluate import score
from tally.ingest.camt053 import parse_camt053
from tally.ingest.csvs import parse_ledger, parse_psp_report
from tally.matching.config import MatchConfig
from tally.matching.engine import reconcile
from tally.synth import generate


def load(ds):
    bank = [i for stmt in parse_camt053(ds.camt053) for i in stmt.items]
    return parse_ledger(ds.ledger_csv) + parse_psp_report(ds.psp_csv) + bank


def test_engine_quality_on_synthetic_month():
    ds = generate(n_orders=3000, n_payouts=800, seed=11)
    sc = score(reconcile(load(ds), MatchConfig(as_of=ds.as_of)), ds)
    assert sc.match_precision >= 0.999
    assert sc.match_recall >= 0.97
    assert sc.break_recall >= 0.93


def test_ambiguity_guard_trades_review_volume_for_fewer_wrong_matches():
    ds = generate(n_orders=1000, n_payouts=2000, seed=5)
    items = load(ds)
    guarded = score(reconcile(items, MatchConfig(as_of=ds.as_of)), ds)
    greedy = score(reconcile(items, MatchConfig(as_of=ds.as_of, assignment="greedy")), ds)
    assert guarded.wrong_matches < greedy.wrong_matches
    assert guarded.review_items > 0


def test_rerun_over_its_own_matches_raises_exactly_the_same_breaks():
    """Review groups must not change shape when confident matches leave a component;
    otherwise every run churns the break queue (found at 100k items, not at 1k)."""
    from collections import defaultdict

    ds = generate(n_orders=8000, n_payouts=4000, seed=42)
    items = load(ds)
    cfg = MatchConfig(as_of=ds.as_of)
    first = reconcile(items, cfg)
    legs = defaultdict(set)
    for m in first.matches:
        for i in (*m.left, *m.right):
            legs[i].add(m.leg)
    second = reconcile(items, cfg, {k: frozenset(v) for k, v in legs.items()})
    as_set = lambda r: {(b.kind, b.items) for b in r.breaks}
    assert second.matches == ()
    assert as_set(second) == as_set(first)
