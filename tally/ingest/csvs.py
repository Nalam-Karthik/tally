"""CSV readers for the gateway settlement report and our ledger export.

Every row is validated and every problem is reported with its line number; a file with any
bad row is rejected whole, so a half-loaded file can never make the books look reconciled.
"""

import csv
import io
from datetime import date

from tally.domain import Channel, Direction, Item, Source
from tally.money import MoneyError, to_minor

PSP_COLUMNS = ("payment_id", "order_id", "amount", "fee", "tax", "currency", "captured_on", "settlement_id", "type")
LEDGER_COLUMNS = ("entry_id", "reference", "amount", "currency", "direction", "value_date", "channel", "narration")


class CsvError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems[:20]) + (f" (+{len(problems) - 20} more)" if len(problems) > 20 else ""))
        self.problems = problems


def _rows(data: bytes, required: tuple[str, ...]) -> list[tuple[int, dict]]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CsvError([f"file is not UTF-8: {exc}"]) from exc
    reader = csv.DictReader(io.StringIO(text))
    missing = [c for c in required if c not in (reader.fieldnames or [])]
    if missing:
        raise CsvError([f"missing columns: {', '.join(missing)}"])
    return [(n, row) for n, row in enumerate(reader, start=2)]


def parse_psp_report(data: bytes) -> list[Item]:
    items, problems = [], []
    for line, row in _rows(data, PSP_COLUMNS):
        try:
            currency = row["currency"].strip().upper()
            kind = row["type"].strip().lower()
            if kind not in ("payment", "refund"):
                raise ValueError(f"type must be payment or refund, got {kind!r}")
            amount = to_minor(row["amount"], currency)
            fee = to_minor(row["fee"] or "0", currency) + to_minor(row["tax"] or "0", currency)
            if amount <= 0 or fee < 0:
                raise ValueError("amount must be positive and fee non-negative")
            items.append(
                Item(
                    id=f"psp:{row['payment_id'].strip()}",
                    source=Source.PSP,
                    amount=amount,
                    currency=currency,
                    direction=Direction.CREDIT if kind == "payment" else Direction.DEBIT,
                    value_date=date.fromisoformat(row["captured_on"].strip()),
                    reference=row["order_id"].strip() or None,
                    narration=row["payment_id"].strip(),
                    group_key=row["settlement_id"].strip() or None,
                    channel=Channel.PSP,
                    fee=fee,
                )
            )
        except (MoneyError, ValueError, KeyError) as exc:
            problems.append(f"line {line}: {exc}")
    if problems:
        raise CsvError(problems)
    return items


def parse_ledger(data: bytes) -> list[Item]:
    items, problems = [], []
    for line, row in _rows(data, LEDGER_COLUMNS):
        try:
            currency = row["currency"].strip().upper()
            amount = to_minor(row["amount"], currency)
            if amount <= 0:
                raise ValueError("amount must be positive")
            items.append(
                Item(
                    id=f"ledger:{row['entry_id'].strip()}",
                    source=Source.LEDGER,
                    amount=amount,
                    currency=currency,
                    direction=Direction(row["direction"].strip().upper()),
                    value_date=date.fromisoformat(row["value_date"].strip()),
                    reference=row["reference"].strip() or None,
                    narration=row["narration"].strip(),
                    channel=Channel(row["channel"].strip().lower()),
                )
            )
        except (MoneyError, ValueError, KeyError) as exc:
            problems.append(f"line {line}: {exc}")
    if problems:
        raise CsvError(problems)
    return items
