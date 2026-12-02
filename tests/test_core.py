import sqlite3
from datetime import date
from decimal import Decimal

import pytest

from ledgerops.ledger import Entry, Ledger, LedgerError, Line
from ledgerops.money import fmt, from_minor, to_minor
from ledgerops.recon import open_breaks, reconcile
from ledgerops.sample import CASH, PERIOD_END, build_ledger, statement
from ledgerops.statements import read_camt053, read_csv


def small() -> Ledger:
    led = Ledger()
    led.add_account("1010", "Bank", "asset", "USD", is_cash=True)
    led.add_account("4000", "Revenue", "income", "USD")
    led.add_account("5000", "Bank EUR", "asset", "EUR")
    return led


def je(key: str, amount: int = 1000, d: date = date(2026, 11, 5)) -> Entry:
    return Entry(d, "test", [Line("1010", debit=amount), Line("4000", credit=amount)], key)


def test_money_never_uses_float():
    assert to_minor("1,234.56", "USD") == 123456
    assert to_minor(Decimal("10"), "JPY") == 10
    assert from_minor(123456, "USD") == Decimal("1234.56")
    assert fmt(-3500, "USD") == "-35.00 USD"
    with pytest.raises(TypeError):
        to_minor(12.5, "USD")
    with pytest.raises(ValueError):
        to_minor("1.234", "USD")


def test_entries_must_balance_and_be_single_currency():
    led = small()
    with pytest.raises(LedgerError, match="does not balance"):
        led.post(Entry(date(2026, 11, 1), "x", [Line("1010", debit=100), Line("4000", credit=99)], "k1"), "t")
    with pytest.raises(LedgerError, match="mixes currencies"):
        led.post(
            Entry(date(2026, 11, 1), "x", [Line("1010", debit=100), Line("5000", credit=100)], "k2"), "t"
        )
    with pytest.raises(LedgerError, match="exactly one"):
        led.post(
            Entry(
                date(2026, 11, 1), "x", [Line("1010", debit=100, credit=100), Line("4000", credit=0)], "k3"
            ),
            "t",
        )


def test_idempotent_posting_and_immutability():
    led = small()
    a = led.post(je("same-key"), "t")
    b = led.post(je("same-key"), "t")
    assert a == b and led.balance("1010") == 1000
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        led.db.execute("UPDATE lines SET debit = 1 WHERE entry_id = ?", (a,))
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        led.db.execute("DELETE FROM entries WHERE id = ?", (a,))


def test_reversal_and_closed_period():
    led = small()
    a = led.post(je("k"), "t")
    r = led.reverse(a, date(2026, 11, 6), "wrong", "t")
    assert led.balance("1010") == 0 and led.entry(r)["reverses"] == a
    with pytest.raises(LedgerError, match="already reversed"):
        led.reverse(a, date(2026, 11, 6), "again", "t")
    led.close_period("2026-10")
    with pytest.raises(LedgerError, match="closed"):
        led.post(je("old", d=date(2026, 10, 31)), "t")
    assert led.trial_balance() == {"USD": 0}


def test_sample_reconciliation_finds_exactly_the_planted_breaks():
    led = build_ledger()
    res = reconcile(led, CASH, statement(), "RUN-test00000001", PERIOD_END)
    got = sorted((b.kind, b.hint, b.evidence.get("reference")) for b in res.breaks)
    assert got == sorted(
        [
            ("amount_difference", "amount_difference", "PAY-2005"),
            ("amount_difference", "amount_difference", "PAY-2007"),
            ("ledger_only", "duplicate_posting", "INV-1004"),
            ("ledger_only", "timing", "PAY-2012"),
            ("statement_only", "bank_fee", "SVC-FEE-NOV"),
            ("statement_only", "bank_fee", "SVC-CHG-48"),
            ("statement_only", "interest", "INT-NOV"),
            ("statement_only", "unknown", "WX-5521"),
        ]
    )
    assert any(m.rule == "many-to-one(2)" for m in res.matches)  # BATCH-77 settles PAY-2010 + PAY-2011
    assert len(open_breaks(led, "RUN-test00000001")) == 8


def test_statement_readers(tmp_path):
    csv_path = tmp_path / "s.csv"
    csv_path.write_text(
        "date,amount,currency,reference,counterparty,description\n"
        "2026-11-03,-35.00,USD,FEE-1,,MONTHLY FEE\n2026-11-04,1250.10,USD,INV-9,Acme,PAYMENT\n"
    )
    rows = read_csv(csv_path, "1010")
    assert [r.amount for r in rows] == [-3500, 125010] and rows[1].counterparty == "Acme"
    xml = tmp_path / "s.xml"
    xml.write_text("""<?xml version="1.0"?><Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.08">
<BkToCstmrStmt><Stmt>
<Ntry><Amt Ccy="USD">35.00</Amt><CdtDbtInd>DBIT</CdtDbtInd><ValDt><Dt>2026-11-30</Dt></ValDt>
<AcctSvcrRef>SVC-FEE-NOV</AcctSvcrRef><NtryDtls><TxDtls><RmtInf><Ustrd>MONTHLY FEE</Ustrd></RmtInf></TxDtls></NtryDtls></Ntry>
<Ntry><Amt Ccy="USD">12500.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><ValDt><Dt>2026-11-03</Dt></ValDt>
<NtryDtls><TxDtls><Refs><EndToEndId>INV-1001</EndToEndId></Refs><RltdPties><Dbtr><Nm>Acme Logistics</Nm></Dbtr></RltdPties>
<RmtInf><Ustrd>PAYMENT INV-1001</Ustrd></RmtInf></TxDtls></NtryDtls></Ntry>
</Stmt></BkToCstmrStmt></Document>""")
    rows = read_camt053(xml, "1010")
    assert [(r.amount, r.reference, r.counterparty) for r in rows] == [
        (-3500, "SVC-FEE-NOV", ""),
        (1250000, "INV-1001", "Acme Logistics"),
    ]
