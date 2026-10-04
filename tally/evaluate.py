"""Scores an engine result against a synthetic dataset's answer key."""

from collections import Counter
from dataclasses import dataclass

from tally.domain import BreakKind, Result
from tally.synth import Dataset


@dataclass(frozen=True)
class Score:
    match_precision: float
    match_recall: float
    break_precision: float
    break_recall: float
    wrong_matches: int
    review_items: int
    missed_breaks: dict
    extra_breaks: dict


def _ratio(num: int, den: int) -> float:
    return num / den if den else 1.0


def score(result: Result, ds: Dataset) -> Score:
    def canon(ids) -> frozenset:
        return frozenset(ds.aliases.get(i, i) for i in ids)

    truth_m = {(leg, canon(left), canon(right)) for leg, left, right in ds.true_matches}
    pred_m = {(m.leg, canon(m.left), canon(m.right)) for m in result.matches}
    review = [b for b in result.breaks if b.kind is BreakKind.NEEDS_REVIEW]
    truth_b = {(k, canon(ids)) for k, ids in ds.true_breaks}
    pred_b = {(b.kind, canon(b.items)) for b in result.breaks if b.kind is not BreakKind.NEEDS_REVIEW}
    hit_m, hit_b = len(pred_m & truth_m), len(pred_b & truth_b)
    return Score(
        match_precision=_ratio(hit_m, len(pred_m)),
        match_recall=_ratio(hit_m, len(truth_m)),
        break_precision=_ratio(hit_b, len(pred_b)),
        break_recall=_ratio(hit_b, len(truth_b)),
        wrong_matches=len(pred_m - truth_m),
        review_items=sum(len(b.items) for b in review),
        missed_breaks=dict(Counter(k.value for k, _ in truth_b - pred_b)),
        extra_breaks=dict(Counter(k.value for k, _ in pred_b - truth_b)),
    )
