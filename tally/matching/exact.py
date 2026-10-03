"""Stage 1: pair items that carry the same reference on both sides."""

from collections import defaultdict
from dataclasses import dataclass

from tally.domain import Break, BreakKind, Item, Leg, Match, Rule, business_days_between
from tally.matching.keys import norm_ref


@dataclass(frozen=True, slots=True)
class StageOutcome:
    matches: list[Match]
    breaks: list[Break]
    left: list[Item]  # still unmatched
    right: list[Item]


def _compatible(a: Item, b: Item) -> bool:
    return a.currency == b.currency and a.direction == b.direction


def match_exact(
    left: list[Item], right: list[Item], leg: Leg, window_days: int, already: frozenset[str] = frozenset()
) -> StageOutcome:
    """Same reference + same amount + value dates within the window is a match.

    Same reference with a different amount is not left unmatched on both sides: that would
    surface as two unrelated breaks and hide the real problem, so it is paired into a single
    AMOUNT_MISMATCH break. A second item reusing an already-matched reference on the same side
    is a DUPLICATE (a double-booked order or a double-posted bank entry).

    `already` holds ids matched on this leg by earlier runs. They are not matched again, but
    their references still count, so a copy arriving later is still caught as a duplicate.
    """
    used: set[str] = set(already)
    used_left_refs = {r for i in left if i.id in already and (r := norm_ref(i.reference))}
    used_right_refs = {r for i in right if i.id in already and (r := norm_ref(i.reference))}
    by_ref: dict[str, list[Item]] = defaultdict(list)
    for item in right:
        if item.id not in used and (ref := norm_ref(item.reference)) is not None:
            by_ref[ref].append(item)

    matches: list[Match] = []
    breaks: list[Break] = []

    for item in sorted(left, key=lambda i: (i.value_date, i.id)):
        ref = norm_ref(item.reference)
        if ref is None or item.id in used:
            continue
        candidates = [c for c in by_ref.get(ref, ()) if c.id not in used and _compatible(item, c)]
        if not candidates:
            continue
        nearest = sorted(candidates, key=lambda c: (business_days_between(item.value_date, c.value_date), c.id))
        exact = [
            c
            for c in nearest
            if c.amount == item.amount and business_days_between(item.value_date, c.value_date) <= window_days
        ]
        if exact:
            other = exact[0]
            matches.append(Match(leg, Rule.EXACT_REFERENCE, (item.id,), (other.id,), 1.0, {"reference": ref}))
        else:
            other = nearest[0]
            breaks.append(
                Break(
                    BreakKind.AMOUNT_MISMATCH,
                    (item.id, other.id),
                    abs(item.amount - other.amount),
                    item.currency,
                    {"reference": ref, "left_amount": item.amount, "right_amount": other.amount, "leg": leg.value},
                )
            )
        used.update((item.id, other.id))
        used_left_refs.add(ref)
        used_right_refs.add(ref)

    remaining_left, remaining_right = [], []
    for items, used_refs, out in ((left, used_left_refs, remaining_left), (right, used_right_refs, remaining_right)):
        for item in items:
            if item.id in used:
                continue
            ref = norm_ref(item.reference)
            if ref is not None and ref in used_refs:
                breaks.append(
                    Break(
                        BreakKind.DUPLICATE,
                        (item.id,),
                        item.amount,
                        item.currency,
                        {"reference": ref, "source": item.source.value},
                    )
                )
                used.add(item.id)
            else:
                out.append(item)
    return StageOutcome(matches, breaks, remaining_left, remaining_right)
