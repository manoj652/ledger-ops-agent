"""Bank statement import: CSV and ISO 20022 camt.053 (the subset banks send for account statements)."""

from __future__ import annotations

import csv
import hashlib
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .money import to_minor


@dataclass
class StatementLine:
    id: str
    account: str  # ledger cash account the statement belongs to
    value_date: date
    amount: int  # signed minor units: + money in, - money out
    currency: str
    reference: str
    counterparty: str
    description: str  # free text from the bank: untrusted, may contain anything


def _line_id(*parts: object) -> str:
    return "SL-" + hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:10]


def read_csv(path: str | Path, account: str) -> list[StatementLine]:
    """Columns: date, amount, currency, reference, counterparty, description (amount signed)."""
    out = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for i, row in enumerate(csv.DictReader(f)):
            cur = row["currency"].strip().upper()
            d = date.fromisoformat(row["date"].strip())
            amt = to_minor(row["amount"], cur)
            out.append(
                StatementLine(
                    _line_id(path, i, d, amt, row.get("reference")),
                    account,
                    d,
                    amt,
                    cur,
                    (row.get("reference") or "").strip(),
                    (row.get("counterparty") or "").strip(),
                    (row.get("description") or "").strip(),
                )
            )
    return out


_NS = {"c": "urn:iso:std:iso:20022:tech:xsd:camt.053.001.08"}


def read_camt053(path: str | Path, account: str) -> list[StatementLine]:
    tree = ET.parse(path)
    root = tree.getroot()
    ns = {"c": root.tag.split("}")[0].strip("{")} if root.tag.startswith("{") else _NS
    out = []
    for i, ntry in enumerate(root.iter(f"{{{ns['c']}}}Ntry")):
        amt_el = ntry.find("c:Amt", ns)
        cur = amt_el.get("Ccy", "USD")
        amt = to_minor(amt_el.text, cur)
        if ntry.findtext("c:CdtDbtInd", "", ns) == "DBIT":
            amt = -amt
        d = date.fromisoformat(
            (ntry.findtext("c:ValDt/c:Dt", None, ns) or ntry.findtext("c:BookgDt/c:Dt", "", ns))[:10]
        )
        ref = ntry.findtext(".//c:EndToEndId", "", ns) or ntry.findtext("c:AcctSvcrRef", "", ns)
        cpty = ntry.findtext(".//c:RltdPties//c:Nm", "", ns)
        desc = " ".join(x.text or "" for x in ntry.iter(f"{{{ns['c']}}}Ustrd")) or ntry.findtext(
            "c:AddtlNtryInf", "", ns
        )
        out.append(
            StatementLine(
                _line_id(path, i, d, amt, ref), account, d, amt, cur, ref.strip(), cpty.strip(), desc.strip()
            )
        )
    return out


def read_statement(path: str | Path, account: str) -> list[StatementLine]:
    p = Path(path)
    return read_camt053(p, account) if p.suffix.lower() == ".xml" else read_csv(p, account)
