"""ISO 20022 camt.053 (bank-to-customer statement) parser.

Parsed with defusedxml: a statement is a file from outside our trust boundary and plain
ElementTree would expand entity bombs. Namespace-agnostic, so camt.053.001.02 and .08 both
work. A batch-booked entry (one <Ntry> with several <TxDtls>, each with its own amount) is
split into one item per transaction, because that is the granularity our ledger books at.
"""

from dataclasses import dataclass
from datetime import date
from xml.etree.ElementTree import Element

from defusedxml.ElementTree import fromstring

from tally.domain import Channel, Direction, Item, Source
from tally.money import to_minor


class StatementError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Statement:
    statement_id: str
    account: str
    currency: str | None
    items: tuple[Item, ...]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el: Element | None, *path: str) -> Element | None:
    for name in path:
        if el is None:
            return None
        el = next((c for c in el if _local(c.tag) == name), None)
    return el


def _children(el: Element, name: str) -> list[Element]:
    return [c for c in el if _local(c.tag) == name]


def _text(el: Element | None, *path: str) -> str | None:
    found = _child(el, *path)
    return found.text.strip() if found is not None and found.text else None


def _date(el: Element | None) -> date | None:
    raw = _text(el, "Dt") or (_text(el, "DtTm") or "")[:10]
    return date.fromisoformat(raw) if raw else None


def _amount(el: Element, where: str) -> tuple[int, str]:
    amt = _child(el, "Amt")
    if amt is None:
        amt = _child(el, "AmtDtls", "TxAmt", "Amt")
    if amt is None or not amt.text or "Ccy" not in amt.attrib:
        raise StatementError(f"{where}: missing <Amt Ccy=...>")
    currency = amt.attrib["Ccy"]
    return to_minor(amt.text, currency), currency


def parse_camt053(data: bytes) -> list[Statement]:
    try:
        root = fromstring(data)
    except Exception as exc:  # defusedxml raises several unrelated types
        raise StatementError(f"not a well-formed statement: {exc}") from exc
    report = _child(root, "BkToCstmrStmt")
    if report is None:
        raise StatementError("no <BkToCstmrStmt>: not a camt.053 document")
    return [_statement(stmt) for stmt in _children(report, "Stmt")]


def _statement(stmt: Element) -> Statement:
    stmt_id = _text(stmt, "Id") or "unknown"
    account = _text(stmt, "Acct", "Id", "IBAN") or _text(stmt, "Acct", "Id", "Othr", "Id")
    if not account:
        raise StatementError(f"statement {stmt_id}: no account id")
    items = []
    for n, entry in enumerate(_children(stmt, "Ntry")):
        items.extend(_entry(entry, f"{stmt_id}/{n}", account))
    return Statement(stmt_id, account, _text(stmt, "Acct", "Ccy"), tuple(items))


def _entry(entry: Element, where: str, account: str) -> list[Item]:
    if _text(entry, "Sts") in ("PDNG", "Pending"):
        return []  # not booked yet; it will reappear as BOOK on a later statement
    indicator = _text(entry, "CdtDbtInd")
    if indicator not in ("CRDT", "DBIT"):
        raise StatementError(f"{where}: CdtDbtInd must be CRDT or DBIT, got {indicator!r}")
    direction = Direction(indicator)
    value_date = _date(_child(entry, "ValDt")) or _date(_child(entry, "BookgDt"))
    if value_date is None:
        raise StatementError(f"{where}: no value or booking date")
    entry_ref = _text(entry, "AcctSvcrRef") or where
    entry_info = _text(entry, "AddtlNtryInf") or ""

    details = [tx for d in _children(entry, "NtryDtls") for tx in _children(d, "TxDtls")]
    if len(details) <= 1:
        amount, currency = _amount(entry, where)
        tx = details[0] if details else None
        return [_item(f"{account}:{entry_ref}", amount, currency, direction, value_date, tx, entry_info)]

    items = []
    for k, tx in enumerate(details):
        amount, currency = _amount(tx, f"{where}/tx{k}")
        items.append(_item(f"{account}:{entry_ref}:{k}", amount, currency, direction, value_date, tx, entry_info))
    entry_amount, _ = _amount(entry, where)
    if sum(i.amount for i in items) != entry_amount:
        raise StatementError(f"{where}: transaction details do not sum to the entry amount")
    return items


def _item(item_id, amount, currency, direction, value_date, tx: Element | None, entry_info: str) -> Item:
    reference = None
    narration = entry_info
    if tx is not None:
        reference = _text(tx, "Refs", "EndToEndId")
        if reference == "NOTPROVIDED":
            reference = None
        # Explicit None check: an ElementTree element with no children is falsy.
        rmt = _child(tx, "RmtInf")
        lines = _children(rmt, "Ustrd") if rmt is not None else []
        remittance = " ".join(t.text.strip() for t in lines if t.text)
        narration = " ".join(p for p in (entry_info, remittance) if p)
    return Item(
        item_id, Source.BANK, amount, currency, direction, value_date, reference, narration, channel=Channel.BANK
    )
