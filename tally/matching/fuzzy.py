"""Stage 3: items with no usable reference, paired on amount, date and narration.

Candidate pairs are scored, then each connected component of the candidate graph is solved
as an assignment problem. Greedy best-score-first is the obvious approach and is wrong in a
specific way: when two payouts of the same amount go out on the same day, greedy can grab
the pair with the slightly higher score and strand the other item, while the optimal
assignment (Hungarian algorithm) maximises total score and keeps both matched. The benchmark
in bench/ measures that difference.
"""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta

import numpy as np
from rapidfuzz import fuzz
from scipy.optimize import linear_sum_assignment

from tally.domain import Break, BreakKind, Item, Leg, Match, Rule, business_days_between
from tally.matching.config import MatchConfig
from tally.matching.keys import norm_text

AMOUNT_WEIGHT, DATE_WEIGHT, TEXT_WEIGHT = 0.45, 0.20, 0.35


@dataclass(frozen=True, slots=True)
class Candidate:
    left: Item
    right: Item
    score: float
    detail: dict


def _tolerance(amount: int, cfg: MatchConfig) -> int:
    return max(cfg.fuzzy_amount_tolerance_minor, amount * cfg.fuzzy_amount_tolerance_bps // 10_000)


def _text(item: Item) -> str:
    return norm_text(f"{item.reference or ''} {item.narration}")


def score_pair(left: Item, right: Item, cfg: MatchConfig, left_text: str, right_text: str) -> Candidate | None:
    tolerance = _tolerance(left.amount, cfg)
    diff = abs(left.amount - right.amount)
    if diff > tolerance:
        return None
    days = business_days_between(left.value_date, right.value_date)
    if days > cfg.date_window_days:
        return None
    amount_score = 1.0 if diff == 0 else 1.0 - diff / (tolerance + 1)
    date_score = 1.0 - days / (cfg.date_window_days + 1)
    text_score = fuzz.token_set_ratio(left_text, right_text) / 100.0
    score = AMOUNT_WEIGHT * amount_score + DATE_WEIGHT * date_score + TEXT_WEIGHT * text_score
    if score < cfg.fuzzy_threshold:
        return None
    detail = {"amount_diff": diff, "business_days": days, "text_similarity": round(text_score, 3)}
    return Candidate(left, right, round(score, 4), detail)


def candidates(left: list[Item], right: list[Item], cfg: MatchConfig) -> list[Candidate]:
    """Blocks on (currency, direction); within a block, finds amounts in tolerance by bisecting
    the sorted distinct amounts and then dates in the window by bisecting each amount's
    date-sorted items. Work is proportional to plausible pairs, not len(left) * len(right)."""
    by_amount: dict[tuple, dict[int, list[Item]]] = defaultdict(lambda: defaultdict(list))
    for item in right:
        by_amount[(item.currency, item.direction)][item.amount].append(item)
    blocks = {}
    for key, groups in by_amount.items():
        index = {}
        for amount, items in groups.items():
            items.sort(key=lambda i: i.value_date)
            index[amount] = (items, [i.value_date for i in items], [_text(i) for i in items])
        blocks[key] = (sorted(index), index)

    # Calendar-day bound wide enough to contain `date_window_days` business days.
    span = timedelta(days=cfg.date_window_days * 7 // 5 + 3)
    out = []
    for item in left:
        block = blocks.get((item.currency, item.direction))
        if block is None:
            continue
        amounts, index = block
        tolerance = _tolerance(item.amount, cfg)
        lo, hi = bisect_left(amounts, item.amount - tolerance), bisect_right(amounts, item.amount + tolerance)
        item_text = None
        for amount in amounts[lo:hi]:
            items, dates, texts = index[amount]
            d_lo = bisect_left(dates, item.value_date - span)
            d_hi = bisect_right(dates, item.value_date + span)
            for idx in range(d_lo, d_hi):
                item_text = item_text or _text(item)
                cand = score_pair(item, items[idx], cfg, item_text, texts[idx])
                if cand is not None:
                    out.append(cand)
    return out


def _components(cands: list[Candidate]) -> list[list[Candidate]]:
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for c in cands:
        a, b = find("L" + c.left.id), find("R" + c.right.id)
        if a != b:
            parent[a] = b
    groups: dict[str, list[Candidate]] = defaultdict(list)
    for c in cands:
        groups[find("L" + c.left.id)].append(c)
    return list(groups.values())


def _assign(score: np.ndarray, valid: set[tuple[int, int]]) -> tuple[list[tuple[int, int]], float]:
    rows, cols = linear_sum_assignment(score, maximize=True)
    # Zero cells mean "no candidate"; the solver still fills them when the sides differ in size.
    pairs = [(r, c) for r, c in zip(rows, cols, strict=True) if (r, c) in valid]
    return pairs, float(sum(score[r, c] for r, c in pairs))


def _solve_optimal(component: list[Candidate], margin: float) -> tuple[list[Candidate], list[set[str]]]:
    """Returns the max-total-score assignment plus groups of ids it cannot vouch for.

    For each chosen pair we forbid it and re-solve. If an assignment matching as many pairs
    comes within `margin` of the best total, the data cannot tell the two apart: the pairs
    that differ between them (and only those) are handed to a reviewer. Each such swap is
    its own review group, so the queue does not change shape when unrelated items in the
    same component get matched or arrive later.
    """
    if len(component) == 1:
        return component, []
    lefts = sorted({c.left.id for c in component})
    rights = sorted({c.right.id for c in component})
    li, ri = {x: n for n, x in enumerate(lefts)}, {x: n for n, x in enumerate(rights)}
    score = np.zeros((len(lefts), len(rights)))
    lookup = {}
    for c in component:
        cell = (li[c.left.id], ri[c.right.id])
        score[cell] = c.score
        lookup[cell] = c
    best, best_total = _assign(score, set(lookup))
    swaps: list[set[str]] = []
    if margin > 0:
        for cell in best:
            without = score.copy()
            without[cell] = 0.0
            alt, alt_total = _assign(without, set(lookup) - {cell})
            if len(alt) == len(best) and alt_total >= best_total - margin:
                # Only the cycle through the forbidden cell matters; other differences are
                # solver tie-breaking that a different swap will report on its own.
                swaps.append(_swap_cycle(cell, set(best), set(alt), lefts, rights))
    return [lookup[cell] for cell in best], _merge(swaps)


def _swap_cycle(start, best: set, alt: set, lefts, rights) -> set[str]:
    """Items on the alternating path of best/alt pairs that passes through `start`."""
    diff = best ^ alt
    rows, cols, frontier = set(), set(), [start]
    while frontier:
        r, c = frontier.pop()
        if r in rows and c in cols:
            continue
        rows.add(r)
        cols.add(c)
        frontier.extend(
            cell
            for cell in diff
            if (cell[0] == r or cell[1] == c) and cell not in frontier and not (cell[0] in rows and cell[1] in cols)
        )
    return {lefts[r] for r in rows} | {rights[c] for c in cols}


def _merge(groups: list[set[str]]) -> list[set[str]]:
    merged: list[set[str]] = []
    for group in groups:
        overlapping = [m for m in merged if m & group]
        for m in overlapping:
            merged.remove(m)
            group = group | m
        merged.append(group)
    return merged


def _solve_greedy(component: list[Candidate]) -> list[Candidate]:
    taken, chosen = set(), []
    for c in sorted(component, key=lambda c: (-c.score, c.left.id, c.right.id)):
        if c.left.id not in taken and c.right.id not in taken:
            taken.update((c.left.id, c.right.id))
            chosen.append(c)
    return chosen


@dataclass(frozen=True, slots=True)
class FuzzyOutcome:
    matches: list[Match]
    review: list[Break]  # ambiguous groups, with the engine's suggested pairing attached


def match_fuzzy(left: list[Item], right: list[Item], leg: Leg, cfg: MatchConfig) -> FuzzyOutcome:
    matches, review = [], []
    for component in _components(candidates(left, right, cfg)):
        if cfg.assignment == "greedy":
            chosen, groups = _solve_greedy(component), []
        else:
            chosen, groups = _solve_optimal(component, cfg.ambiguity_margin)
        doubtful = set().union(*groups)
        for c in chosen:
            if c.left.id not in doubtful and c.right.id not in doubtful:
                matches.append(Match(leg, Rule.FUZZY, (c.left.id,), (c.right.id,), c.score, c.detail))
        for group in groups:
            suggested = [c for c in chosen if c.left.id in group]
            review.append(
                Break(
                    BreakKind.NEEDS_REVIEW,
                    tuple(sorted(group)),
                    sum(c.left.amount for c in suggested),
                    component[0].left.currency,
                    {"leg": leg.value, "suggested": [[c.left.id, c.right.id, c.score] for c in suggested]},
                )
            )
    return FuzzyOutcome(matches, review)
