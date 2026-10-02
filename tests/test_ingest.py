from datetime import date

import pytest

from tally.domain import Direction
from tally.ingest.camt053 import StatementError, parse_camt053
from tally.ingest.camt053_writer import Entry, write_camt053
from tally.ingest.csvs import CsvError, parse_ledger, parse_psp_report

D = date(2026, 9, 7)


def test_parses_what_the_writer_produces():
    xml = write_camt053(
        "S1",
        "IN12HDFC0001",
        "INR",
        [
            Entry("R1", 150050, "INR", "CRDT", D, "E2E-1", "NEFT CR ACME", "inv 7"),
            Entry("R2", 9900, "INR", "DBIT", D, None, "CHARGES"),
        ],
    )
    [stmt] = parse_camt053(xml)
    first, second = stmt.items
    assert stmt.account == "IN12HDFC0001"
    assert (first.id, first.amount, first.direction, first.reference) == (
        "IN12HDFC0001:R1",
        150050,
        Direction.CREDIT,
        "E2E-1",
    )
    assert first.narration == "NEFT CR ACME inv 7"
    assert second.reference is None  # NOTPROVIDED is not a reference


BATCH = b"""<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02"><BkToCstmrStmt><Stmt><Id>S</Id>
<Acct><Id><Othr><Id>ACC1</Id></Othr></Id></Acct>
<Ntry><Amt Ccy="INR">300.00</Amt><CdtDbtInd>DBIT</CdtDbtInd><Sts>BOOK</Sts><ValDt><Dt>2026-09-07</Dt></ValDt>
<AcctSvcrRef>B1</AcctSvcrRef><NtryDtls>
<TxDtls><Refs><EndToEndId>P1</EndToEndId></Refs><AmtDtls><TxAmt><Amt Ccy="INR">100.00</Amt></TxAmt></AmtDtls></TxDtls>
<TxDtls><Refs><EndToEndId>P2</EndToEndId></Refs><AmtDtls><TxAmt><Amt Ccy="INR">{second}</Amt></TxAmt></AmtDtls></TxDtls>
</NtryDtls></Ntry>
<Ntry><Amt Ccy="INR">5.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Sts>PDNG</Sts><ValDt><Dt>2026-09-07</Dt></ValDt></Ntry>
</Stmt></BkToCstmrStmt></Document>"""


def test_splits_batch_booked_entry_and_skips_pending_entries():
    [stmt] = parse_camt053(BATCH.replace(b"{second}", b"200.00"))
    assert [(i.id, i.amount, i.reference) for i in stmt.items] == [
        ("ACC1:B1:0", 10000, "P1"),
        ("ACC1:B1:1", 20000, "P2"),
    ]


def test_rejects_batch_whose_details_do_not_sum_to_the_entry():
    with pytest.raises(StatementError, match="do not sum"):
        parse_camt053(BATCH.replace(b"{second}", b"150.00"))


def test_refuses_entity_expansion_attacks():
    bomb = b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;">]><Document>&b;</Document>'
    with pytest.raises(StatementError):
        parse_camt053(bomb)


def test_rejects_non_statement_xml():
    with pytest.raises(StatementError, match=r"camt\.053"):
        parse_camt053(b"<Document><Other/></Document>")


def test_psp_report_rejects_whole_file_and_reports_every_bad_line():
    data = (
        b"payment_id,order_id,amount,fee,tax,currency,captured_on,settlement_id,type\n"
        b"pay_1,o1,100.00,2.00,0.36,INR,2026-09-07,S1,payment\n"
        b"pay_2,o2,abc,2.00,0.36,INR,2026-09-07,S1,payment\n"
        b"pay_3,o3,10.00,0,0,INR,2026-09-07,S1,chargeback\n"
    )
    with pytest.raises(CsvError) as err:
        parse_psp_report(data)
    assert [p.split(":")[0] for p in err.value.problems] == ["line 3", "line 4"]


def test_psp_fee_includes_tax():
    data = (
        b"payment_id,order_id,amount,fee,tax,currency,captured_on,settlement_id,type\n"
        b"pay_1,o1,100.00,2.00,0.36,INR,2026-09-07,S1,payment\n"
    )
    [row] = parse_psp_report(data)
    assert (row.amount, row.fee, row.group_key) == (10000, 236, "S1")


def test_ledger_requires_columns():
    with pytest.raises(CsvError, match="missing columns"):
        parse_ledger(b"entry_id,amount\n1,2\n")
