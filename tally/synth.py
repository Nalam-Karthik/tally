"""Synthetic three-way reconciliation data with an answer key.

Produces the same artefacts a finance team receives (ledger CSV, gateway settlement CSV,
camt.053 bank statement) plus the ground truth: which items truly belong together and which
breaks a correct engine must raise. Noise is injected at known rates so the benchmark can
report real precision and recall, not "percentage matched".
"""

import csv
import io
import random
import string
from dataclasses import dataclass, field
from datetime import date, timedelta

from tally.domain import BreakKind, Leg
from tally.ingest.camt053_writer import Entry, write_camt053
from tally.money import to_decimal

IBAN = "IN12HDFC00000001234567"
_FIRST = [
    "Sharma",
    "Gupta",
    "Reddy",
    "Iyer",
    "Patel",
    "Khan",
    "Singh",
    "Nair",
    "Rao",
    "Das",
    "Mehta",
    "Joshi",
    "Kapoor",
    "Verma",
    "Bose",
    "Pillai",
    "Chopra",
    "Malhotra",
    "Shetty",
    "Naidu",
]
_SECOND = [
    "Logistics",
    "Traders",
    "Textiles",
    "Foods",
    "Packaging",
    "Electricals",
    "Pharma",
    "Steel",
    "Motors",
    "Agencies",
    "Enterprises",
    "Solutions",
    "Exports",
    "Chemicals",
    "Plastics",
]
_SUFFIX = ["Pvt Ltd", "LLP", "& Co", "Industries", "Pvt Ltd", ""]


@dataclass(frozen=True)
class Noise:
    missing_in_psp: float = 0.004  # order booked, gateway never captured it
    unknown_psp: float = 0.003  # gateway captured a payment we never booked
    psp_amount_mismatch: float = 0.003
    ledger_duplicate: float = 0.002
    fee_overcharge: float = 0.002
    unsettled_batch: float = 0.03  # share of settlement batches whose credit never arrives
    payout_missing_in_bank: float = 0.005
    bank_charges: float = 0.01  # unexplained small debits per payout
    payout_without_e2e: float = 0.45  # bank strips the end-to-end id; only fuzzy can match
    bulk_narration: float = 0.2  # of those, narration names a bulk file instead of the payee
    recurring_share: float = 0.25  # payouts sent in same-amount runs (rent, retainers)
    typo: float = 0.15


@dataclass
class Dataset:
    ledger_csv: bytes
    psp_csv: bytes
    camt053: bytes
    as_of: date
    true_matches: set[tuple[Leg, frozenset, frozenset]] = field(default_factory=set)
    true_breaks: set[tuple[BreakKind, frozenset]] = field(default_factory=set)
    aliases: dict[str, str] = field(default_factory=dict)  # interchangeable item ids (duplicate bookings)


class _Gen:
    def __init__(self, seed: int, start: date, days: int, noise: Noise):
        self.r = random.Random(seed)
        self.start, self.days, self.noise = start, days, noise
        self.ledger: list[dict] = []
        self.psp: list[dict] = []
        self.bank: list[Entry] = []
        self.ds = Dataset(b"", b"", b"", start)
        self._seq = 0

    def chance(self, p: float) -> bool:
        return self.r.random() < p

    def uid(self, prefix: str, n: int = 10) -> str:
        self._seq += 1
        return (
            prefix + "".join(self.r.choices(string.ascii_uppercase + string.digits, k=n - 4)) + f"{self._seq:04d}"[-4:]
        )

    def business_day(self, offset: int) -> date:
        d = self.start + timedelta(days=offset)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        return d

    def next_business_days(self, d: date, n: int) -> date:
        while n > 0:
            d += timedelta(days=1)
            if d.weekday() < 5:
                n -= 1
        return d

    def typo(self, text: str) -> str:
        if not self.chance(self.noise.typo) or len(text) < 6:
            return text
        i = self.r.randrange(1, len(text) - 1)
        return text[:i] + text[i + 1] + text[i] + text[i + 2 :]

    def payee(self) -> str:
        return " ".join(p for p in (self.r.choice(_FIRST), self.r.choice(_SECOND), self.r.choice(_SUFFIX)) if p)

    def ledger_row(self, ref, amount, direction, d, channel, narration) -> str:
        entry_id = self.uid("L")
        self.ledger.append(
            {
                "entry_id": entry_id,
                "reference": ref,
                "amount": str(to_decimal(amount, "INR")),
                "currency": "INR",
                "direction": direction,
                "value_date": d.isoformat(),
                "channel": channel,
                "narration": narration,
            }
        )
        return f"ledger:{entry_id}"

    def bank_entry(self, amount, direction, d, e2e=None, narration="", remittance="") -> str:
        ref = self.uid("B", 14)
        self.bank.append(Entry(ref, amount, "INR", direction, d, e2e, narration, remittance))
        return f"{IBAN}:{ref}"


def _orders(g: _Gen, n_orders: int) -> None:
    n = g.noise
    batches: dict[date, tuple[str, list[str], list[int]]] = {}
    for _ in range(n_orders):
        d = g.business_day(g.r.randrange(g.days))
        order = g.uid("order_", 14)
        amount = g.r.randrange(99_00, 50_000_00, 100) if g.chance(0.7) else g.r.randrange(1_00, 5_000_00)
        captured = amount
        if g.chance(n.psp_amount_mismatch):
            captured = amount + g.r.choice([-1, 1]) * g.r.randrange(1_00, 500_00)
            captured = max(captured, 100)
        fee = (captured * 200 + 9_999) // 10_000  # 2% MDR + 18% GST on the fee = 2.36%
        fee_tax = (fee * 18 + 99) // 100
        overcharged = g.chance(n.fee_overcharge)
        if overcharged:
            fee *= 3
        missing_psp = g.chance(n.missing_in_psp)
        ledger_id = g.ledger_row(order, amount, "CRDT", d, "psp", f"order {order}")
        if g.chance(n.ledger_duplicate):
            dup = g.ledger_row(order, amount, "CRDT", d, "psp", f"order {order}")
            g.ds.true_breaks.add((BreakKind.DUPLICATE, frozenset({dup})))
            # Either copy may legitimately be the one flagged; evaluation treats them as one.
            g.ds.aliases[dup] = ledger_id
        if missing_psp:
            g.ds.true_breaks.add((BreakKind.MISSING_IN_PSP, frozenset({ledger_id})))
            continue
        psp_id = _psp_row(g, order, captured, fee, fee_tax, d, batches)
        if captured != amount:
            g.ds.true_breaks.add((BreakKind.AMOUNT_MISMATCH, frozenset({ledger_id, psp_id})))
        else:
            g.ds.true_matches.add((Leg.LEDGER_PSP, frozenset({ledger_id}), frozenset({psp_id})))
        if overcharged:
            g.ds.true_breaks.add((BreakKind.FEE_OVERCHARGE, frozenset({psp_id})))
    for _ in range(int(n_orders * n.unknown_psp)):
        d = g.business_day(g.r.randrange(g.days))
        amount = g.r.randrange(1_00, 20_000_00)
        psp_id = _psp_row(g, g.uid("order_", 14), amount, (amount * 2 + 99) // 100, 0, d, batches)
        g.ds.true_breaks.add((BreakKind.UNKNOWN_PSP_PAYMENT, frozenset({psp_id})))
    for d, (settlement, ids, nets) in sorted(batches.items()):
        if g.chance(n.unsettled_batch):
            g.ds.true_breaks.add((BreakKind.UNSETTLED_BATCH, frozenset(ids)))
            continue
        credit_date = g.next_business_days(d, 1)
        bank_id = g.bank_entry(
            sum(nets), "CRDT", credit_date, None, f"NEFT CR PAYGATE SETL {settlement}", f"settlement {settlement}"
        )
        g.ds.true_matches.add((Leg.PSP_BANK, frozenset(ids), frozenset({bank_id})))


def _psp_row(g: _Gen, order, amount, fee, tax, d, batches) -> str:
    payment = g.uid("pay_", 16)
    settlement, ids, nets = batches.setdefault(d, (g.uid("SETL", 14), [], []))
    g.psp.append(
        {
            "payment_id": payment,
            "order_id": order,
            "amount": str(to_decimal(amount, "INR")),
            "fee": str(to_decimal(fee, "INR")),
            "tax": str(to_decimal(tax, "INR")),
            "currency": "INR",
            "captured_on": d.isoformat(),
            "settlement_id": settlement,
            "type": "payment",
        }
    )
    ids.append(f"psp:{payment}")
    nets.append(amount - fee - tax)
    return f"psp:{payment}"


def _payouts(g: _Gen, n_payouts: int) -> None:
    n = g.noise
    # Recurring contracts (rent, retainers) repeat one amount across several payees on the
    # same day. The pool grows with volume, as it does for a real business: a company making
    # 10x the payouts has more contracts, not 10x as many payees on the same five amounts.
    round_amounts = [k * 5_000_00 for k in range(1, 41)]
    contracts = g.r.sample(round_amounts, min(len(round_amounts), 5)) + [
        g.r.randrange(10_000_00, 2_00_000_00, 500_00) for _ in range(max(1, n_payouts // 40))
    ]
    made = 0
    while made < n_payouts:
        d = g.business_day(g.r.randrange(g.days))
        if g.chance(n.recurring_share):
            amount = g.r.choice(contracts)
            run = g.r.randrange(2, 6)
        else:
            amount, run = g.r.randrange(500_00, 5_00_000_00), 1
        for _ in range(run):
            payee = g.payee()
            invoice = f"INV{g.r.randrange(1000, 99999)}"
            ref = g.uid("PO", 12)
            ledger_id = g.ledger_row(ref, amount, "DBIT", d, "bank", f"Payout {payee} {invoice}")
            made += 1
            if g.chance(n.payout_missing_in_bank):
                g.ds.true_breaks.add((BreakKind.MISSING_IN_BANK, frozenset({ledger_id})))
                continue
            lag = g.r.choice([0, 0, 0, 1, 1, 2])
            bank_date = g.next_business_days(d, lag) if lag else d
            # Banks truncate the beneficiary to ~20 characters and upper-case it.
            narration = g.typo(f"NEFT DR {payee.upper()[:20]} {invoice}")
            e2e = None if g.chance(n.payout_without_e2e) else ref
            if e2e is None and g.chance(n.bulk_narration):
                narration = f"BULK NEFT FILE {d:%d%m} {g.r.randrange(100, 999)}"
            bank_id = g.bank_entry(amount, "DBIT", bank_date, e2e, narration)
            g.ds.true_matches.add((Leg.LEDGER_BANK, frozenset({ledger_id}), frozenset({bank_id})))
            if g.chance(n.bank_charges):
                fee_id = g.bank_entry(g.r.choice([5_90, 11_80, 29_50]), "DBIT", bank_date, None, "NEFT CHGS INCL GST")
                g.ds.true_breaks.add((BreakKind.UNKNOWN_BANK_ENTRY, frozenset({fee_id})))


def generate(
    n_orders: int = 2_000,
    n_payouts: int = 500,
    seed: int = 7,
    start: date = date(2026, 9, 1),
    days: int = 28,
    noise: Noise | None = None,
) -> Dataset:
    g = _Gen(seed, start, days, noise or Noise())
    _orders(g, n_orders)
    _payouts(g, n_payouts)
    g.r.shuffle(g.bank)
    g.ds.ledger_csv = _csv(g.ledger)
    g.ds.psp_csv = _csv(g.psp)
    g.ds.camt053 = write_camt053("STMT-" + g.uid("", 10), IBAN, "INR", sorted(g.bank, key=lambda e: e.value_date))
    # Far enough past the last date that every unmatched item is overdue, not pending.
    g.ds.as_of = start + timedelta(days=days + 14)
    return g.ds


def _csv(rows: list[dict]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().encode()
