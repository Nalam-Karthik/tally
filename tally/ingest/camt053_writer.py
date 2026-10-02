"""Writes camt.053.001.08 documents. Used by the synthetic data generator and tests so the
parser is always exercised against real statement XML, never against hand-built Items."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from xml.etree.ElementTree import Element, SubElement, tostring

from tally.money import to_decimal

NS = "urn:iso:std:iso:20022:tech:xsd:camt.053.001.08"


@dataclass(frozen=True, slots=True)
class Entry:
    ref: str  # AcctSvcrRef, unique per account
    amount: int
    currency: str
    direction: str  # CRDT | DBIT
    value_date: date
    end_to_end_id: str | None = None
    narration: str = ""
    remittance: str = ""


def write_camt053(statement_id: str, iban: str, currency: str, entries: Iterable[Entry]) -> bytes:
    doc = Element("Document", xmlns=NS)
    stmt = SubElement(SubElement(doc, "BkToCstmrStmt"), "Stmt")
    SubElement(stmt, "Id").text = statement_id
    acct = SubElement(stmt, "Acct")
    SubElement(SubElement(acct, "Id"), "IBAN").text = iban
    SubElement(acct, "Ccy").text = currency
    for e in entries:
        ntry = SubElement(stmt, "Ntry")
        SubElement(ntry, "Amt", Ccy=e.currency).text = str(to_decimal(e.amount, e.currency))
        SubElement(ntry, "CdtDbtInd").text = e.direction
        SubElement(SubElement(ntry, "Sts"), "Cd").text = "BOOK"
        SubElement(SubElement(ntry, "BookgDt"), "Dt").text = e.value_date.isoformat()
        SubElement(SubElement(ntry, "ValDt"), "Dt").text = e.value_date.isoformat()
        SubElement(ntry, "AcctSvcrRef").text = e.ref
        tx = SubElement(SubElement(ntry, "NtryDtls"), "TxDtls")
        SubElement(SubElement(tx, "Refs"), "EndToEndId").text = e.end_to_end_id or "NOTPROVIDED"
        if e.remittance:
            SubElement(SubElement(tx, "RmtInf"), "Ustrd").text = e.remittance
        if e.narration:
            SubElement(ntry, "AddtlNtryInf").text = e.narration
    return b'<?xml version="1.0" encoding="UTF-8"?>' + tostring(doc)
