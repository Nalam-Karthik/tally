"""Stage 2: a gateway pays out many captured payments as one net bank credit."""

from collections import defaultdict
from dataclasses import dataclass

from tally.domain import Break, BreakKind, Direction, Item, Leg, Match, Rule, business_days_between
from tally.matching.keys import narration_keys, norm_ref


@dataclass(frozen=True, slots=True)
class Batch:
    key: str
    items: tuple[Item, ...]
    net: int
    currency: str
    latest_date: object  # date of the newest payment in the batch

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(i.id for i in self.items)


@dataclass(frozen=True, slots=True)
class BatchOutcome:
    matches: list[Match]
    breaks: list[Break]
    unsettled: list[Batch]  # no bank credit found (yet)
    bank_left: list[Item]


def build_batches(psp_rows: list[Item]) -> tuple[list[Batch], list[Break]]:
    grouped: dict[str, list[Item]] = defaultdict(list)
    for row in psp_rows:
        if row.group_key:
            grouped[norm_ref(row.group_key) or row.group_key].append(row)
    batches, breaks = [], []
    for key, rows in sorted(grouped.items()):
        currencies = {r.currency for r in rows}
        if len(currencies) != 1:
            # A batch mixing currencies can never equal one bank credit; flag it whole.
            total = sum(r.amount for r in rows)
            breaks.append(
                Break(
                    BreakKind.AMOUNT_MISMATCH,
                    tuple(r.id for r in rows),
                    total,
                    rows[0].currency,
                    {"settlement_id": key, "reason": "mixed currencies", "currencies": sorted(currencies)},
                )
            )
            continue
        net = sum(r.amount - r.fee if r.direction is Direction.CREDIT else -(r.amount + r.fee) for r in rows)
        batches.append(Batch(key, tuple(rows), net, rows[0].currency, max(r.value_date for r in rows)))
    return batches, breaks


def match_batches(batches: list[Batch], bank: list[Item], window_days: int) -> BatchOutcome:
    """Find the bank credit carrying the settlement id (as its reference or inside the
    narration) whose amount equals the batch's net. Keying on the settlement id keeps this
    linear; matching sums without a key is subset-sum and is deliberately not attempted."""
    index: dict[str, list[Item]] = defaultdict(list)
    for item in bank:
        if item.direction is not Direction.CREDIT:
            continue
        keys = narration_keys(item.narration)
        if (ref := norm_ref(item.reference)) is not None:
            keys.add(ref)
        for key in keys:
            index[key].append(item)

    used: set[str] = set()
    matches, breaks, unsettled = [], [], []
    for batch in batches:
        candidates = [
            c
            for c in index.get(batch.key, ())
            if c.id not in used
            and c.currency == batch.currency
            and business_days_between(batch.latest_date, c.value_date) <= window_days
        ]
        hit = next((c for c in candidates if c.amount == batch.net), None)
        if hit is not None:
            used.add(hit.id)
            matches.append(
                Match(
                    Leg.PSP_BANK,
                    Rule.SETTLEMENT_BATCH,
                    batch.ids,
                    (hit.id,),
                    1.0,
                    {"settlement_id": batch.key, "payments": len(batch.items), "net": batch.net},
                )
            )
        elif candidates:
            hit = candidates[0]
            used.add(hit.id)
            breaks.append(
                Break(
                    BreakKind.AMOUNT_MISMATCH,
                    (*batch.ids, hit.id),
                    abs(batch.net - hit.amount),
                    batch.currency,
                    {
                        "settlement_id": batch.key,
                        "expected_net": batch.net,
                        "bank_amount": hit.amount,
                        "leg": Leg.PSP_BANK.value,
                    },
                )
            )
        else:
            unsettled.append(batch)
    return BatchOutcome(matches, breaks, unsettled, [b for b in bank if b.id not in used])
