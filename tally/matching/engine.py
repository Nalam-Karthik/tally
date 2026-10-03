"""Three-way reconciliation: ledger <-> gateway <-> bank.

    ledger (orders) ──exact ref──> PSP payments ──settlement batch──> bank credit
    ledger (payouts, direct receipts) ──exact ref, then fuzzy──> bank entries

`reconcile` is a pure function of its inputs: the same items and config always produce the
same matches and breaks, which is what makes a run reproducible and auditable.
"""

from collections.abc import Mapping
from datetime import date

from tally.domain import Break, BreakKind, Channel, Item, Leg, Result, Source, business_days_between
from tally.matching.batch import build_batches, match_batches
from tally.matching.config import MatchConfig
from tally.matching.exact import match_exact
from tally.matching.fuzzy import match_fuzzy


def _overdue(item_date: date, cfg: MatchConfig) -> bool:
    return item_date <= cfg.as_of and business_days_between(item_date, cfg.as_of) > cfg.date_window_days


def _fee_breaks(psp_rows: list[Item], cfg: MatchConfig) -> list[Break]:
    if cfg.mdr_bps is None:
        return []
    breaks = []
    for row in psp_rows:
        allowed = -(-row.amount * cfg.mdr_bps // 10_000) + cfg.fee_tolerance_minor  # ceil
        if row.fee > allowed:
            breaks.append(
                Break(
                    BreakKind.FEE_OVERCHARGE,
                    (row.id,),
                    row.fee - allowed,
                    row.currency,
                    {"fee": row.fee, "allowed": allowed, "mdr_bps": cfg.mdr_bps},
                )
            )
    return breaks


def reconcile(items: list[Item], cfg: MatchConfig, matched: Mapping[str, frozenset[Leg]] | None = None) -> Result:
    """`matched` lists the legs each item is already reconciled on from earlier runs, so a
    run only works on what is still open: a PSP row matched to its order but whose batch
    has not settled yet takes part in leg 2 only."""
    matched = matched or {}

    def open_on(item: Item, leg: Leg) -> bool:
        return leg not in matched.get(item.id, frozenset())

    def done_on(leg: Leg) -> frozenset[str]:
        return frozenset(i for i, legs in matched.items() if leg in legs)

    ledger = [i for i in items if i.source is Source.LEDGER]
    psp = [i for i in items if i.source is Source.PSP]
    bank = [i for i in items if i.source is Source.BANK and open_on(i, Leg.PSP_BANK)]
    matches, breaks, pending = [], [], []

    def leftover(item: Item, kind: BreakKind) -> None:
        if _overdue(item.value_date, cfg):
            breaks.append(
                Break(kind, (item.id,), item.amount, item.currency, {"value_date": item.value_date.isoformat()})
            )
        else:
            pending.append(item.id)

    # Leg 1: our orders vs the gateway's captured payments.
    ledger_psp = [i for i in ledger if i.channel is Channel.PSP]
    leg1 = match_exact(ledger_psp, psp, Leg.LEDGER_PSP, cfg.date_window_days, done_on(Leg.LEDGER_PSP))
    matches += leg1.matches
    breaks += leg1.breaks
    for item in leg1.left:
        leftover(item, BreakKind.MISSING_IN_PSP)
    for item in leg1.right:
        leftover(item, BreakKind.UNKNOWN_PSP_PAYMENT)
    # Fee checks are independent of matching; the service never re-raises a resolved one.
    breaks += _fee_breaks(psp, cfg)

    # Leg 2: gateway settlement batches vs bank credits. Every PSP row belongs in a batch,
    # including ones leg 1 could not explain: the money still landed.
    batches, batch_breaks = build_batches([i for i in psp if open_on(i, Leg.PSP_BANK)])
    breaks += batch_breaks
    leg2 = match_batches(batches, bank, cfg.date_window_days)
    matches += leg2.matches
    breaks += leg2.breaks
    for batch in leg2.unsettled:
        if _overdue(batch.latest_date, cfg):
            breaks.append(
                Break(
                    BreakKind.UNSETTLED_BATCH,
                    batch.ids,
                    abs(batch.net),
                    batch.currency,
                    {"settlement_id": batch.key, "expected_net": batch.net},
                )
            )
        else:
            pending.extend(batch.ids)

    # Leg 3: everything that moves through the bank account directly.
    ledger_bank = [i for i in ledger if i.channel is Channel.BANK]
    leg3 = match_exact(ledger_bank, leg2.bank_left, Leg.LEDGER_BANK, cfg.date_window_days, done_on(Leg.LEDGER_BANK))
    matches += leg3.matches
    breaks += leg3.breaks
    fuzzy = match_fuzzy(leg3.left, leg3.right, Leg.LEDGER_BANK, cfg)
    matches += fuzzy.matches
    breaks += fuzzy.review
    fuzzy_ids = {i for m in fuzzy.matches for i in (*m.left, *m.right)} | {i for b in fuzzy.review for i in b.items}
    for item in leg3.left:
        if item.id not in fuzzy_ids:
            leftover(item, BreakKind.MISSING_IN_BANK)
    for item in leg3.right:
        if item.id not in fuzzy_ids:
            leftover(item, BreakKind.UNKNOWN_BANK_ENTRY)

    # A PSP row can be pending on two legs at once (unbooked and unsettled); report it once.
    return Result(tuple(matches), tuple(breaks), tuple(dict.fromkeys(pending)))
