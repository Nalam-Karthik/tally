"""Domain types shared by ingestion, the matching engine and persistence.

The engine works on these plain frozen dataclasses so it can be unit-tested and benchmarked
without a database; the service layer maps them to and from rows.
"""

from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import StrEnum


class Source(StrEnum):
    LEDGER = "ledger"  # our own books: orders collected, payouts sent
    PSP = "psp"  # payment-gateway settlement report, one row per payment
    BANK = "bank"  # bank statement (ISO 20022 camt.053), one row per booked entry


class Direction(StrEnum):
    CREDIT = "CRDT"
    DEBIT = "DBIT"


class Channel(StrEnum):
    PSP = "psp"  # collected through a payment gateway, settles to the bank in batches
    BANK = "bank"  # moves through the bank account directly (payouts, NEFT/RTGS receipts)


@dataclass(frozen=True, slots=True)
class Item:
    id: str
    source: Source
    amount: int  # minor units, always positive; sign lives in `direction`
    currency: str
    direction: Direction
    value_date: date
    reference: str | None = None  # order id / UTR / EndToEndId
    narration: str = ""
    group_key: str | None = None  # PSP settlement batch id
    channel: Channel = Channel.BANK
    fee: int = 0  # PSP fee + tax deducted before settlement, minor units


class Leg(StrEnum):
    """Which pair of sources a match reconciles. A PSP row legitimately takes part in two
    matches (our order <-> gateway payment, then gateway batch <-> bank credit), so the
    one-match-per-item invariant is per leg."""

    LEDGER_PSP = "ledger_psp"
    PSP_BANK = "psp_bank"
    LEDGER_BANK = "ledger_bank"


class Rule(StrEnum):
    EXACT_REFERENCE = "exact_reference"
    SETTLEMENT_BATCH = "settlement_batch"
    FUZZY = "fuzzy"
    MANUAL = "manual"


class BreakKind(StrEnum):
    MISSING_IN_PSP = "missing_in_psp"  # we booked a collection the gateway never reported
    MISSING_IN_BANK = "missing_in_bank"  # we booked a bank movement the bank never shows
    UNSETTLED_BATCH = "unsettled_batch"  # gateway says it settled, no bank credit arrived
    UNKNOWN_BANK_ENTRY = "unknown_bank_entry"  # money moved that our books don't explain
    UNKNOWN_PSP_PAYMENT = "unknown_psp_payment"  # gateway captured a payment we never booked
    AMOUNT_MISMATCH = "amount_mismatch"  # same reference, different amount
    FEE_OVERCHARGE = "fee_overcharge"  # gateway fee above the contracted rate
    DUPLICATE = "duplicate"  # one reference booked more than once on the same side
    NEEDS_REVIEW = "needs_review"  # several near-equal pairings; a human picks, the engine won't guess


@dataclass(frozen=True, slots=True)
class Match:
    leg: Leg
    rule: Rule
    left: tuple[str, ...]
    right: tuple[str, ...]
    score: float = 1.0
    explanation: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Break:
    kind: BreakKind
    items: tuple[str, ...]
    amount: int  # absolute exposure in minor units
    currency: str
    detail: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Result:
    matches: tuple[Match, ...]
    breaks: tuple[Break, ...]
    pending: tuple[str, ...] = ()  # unmatched but still inside the settlement window

    def matched_ids(self) -> set[str]:
        return {i for m in self.matches for i in (*m.left, *m.right)}


def business_days_between(a: date, b: date) -> int:
    """Weekdays strictly after the earlier date up to and including the later one."""
    lo, hi = min(a, b), max(a, b)
    full_weeks, rest = divmod((hi - lo).days, 7)
    days = full_weeks * 5
    for offset in range(1, rest + 1):
        if (lo + timedelta(days=offset)).weekday() < 5:
            days += 1
    return days
