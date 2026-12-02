"""Deterministic bank reconciliation: match ledger cash lines to statement lines and record the breaks.

The matcher is plain code so its results are reproducible and auditable. It also attaches a *hint* to each
break (bank fee, interest, duplicate posting, timing, amount difference). Hints are evidence for the agent,
not decisions.
"""

from __future__ import annotations

import itertools
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta

from .ledger import Ledger
from .statements import StatementLine

DATE_WINDOW = timedelta(days=3)

BREAKS_SCHEMA = """
CREATE TABLE IF NOT EXISTS statement_lines (
  id TEXT PRIMARY KEY, account TEXT NOT NULL, value_date TEXT NOT NULL, amount INTEGER NOT NULL,
  currency TEXT NOT NULL, reference TEXT, counterparty TEXT, description TEXT
);
CREATE TABLE IF NOT EXISTS breaks (
  id TEXT PRIMARY KEY, run_id TEXT NOT NULL, account TEXT NOT NULL, kind TEXT NOT NULL,
  amount INTEGER NOT NULL, currency TEXT NOT NULL, value_date TEXT NOT NULL,
  statement_line_id TEXT, ledger_ref TEXT, hint TEXT, evidence TEXT,
  status TEXT NOT NULL DEFAULT 'open', resolution TEXT
);
"""


@dataclass
class Match:
    statement_line_id: str
    ledger_refs: list[str]  # "JE-000001#2"
    rule: str


@dataclass
class Break:
    id: str
    kind: str  # statement_only | ledger_only | amount_difference
    amount: int  # statement_only / ledger_only: signed amount; amount_difference: statement - ledger
    currency: str
    value_date: str
    statement_line_id: str | None = None
    ledger_ref: str | None = None
    hint: str = "unknown"
    evidence: dict = field(default_factory=dict)
    status: str = "open"


@dataclass
class ReconResult:
    run_id: str
    account: str
    matches: list[Match]
    breaks: list[Break]
    statement_total: int
    ledger_total: int

    def summary(self) -> dict:
        return {
            "run_id": self.run_id,
            "account": self.account,
            "matched": len(self.matches),
            "breaks": len(self.breaks),
            "statement_total": self.statement_total,
            "ledger_total": self.ledger_total,
            "by_hint": {
                h: sum(1 for b in self.breaks if b.hint == h) for h in sorted({b.hint for b in self.breaks})
            },
        }


def _ensure(ledger: Ledger) -> None:
    ledger.db.executescript(BREAKS_SCHEMA)


def store_statement(ledger: Ledger, lines: list[StatementLine]) -> None:
    _ensure(ledger)
    with ledger.db:
        ledger.db.executemany(
            "INSERT OR IGNORE INTO statement_lines VALUES (?,?,?,?,?,?,?,?)",
            [
                (
                    s.id,
                    s.account,
                    s.value_date.isoformat(),
                    s.amount,
                    s.currency,
                    s.reference,
                    s.counterparty,
                    s.description,
                )
                for s in lines
            ],
        )


_FEE = re.compile(r"\b(fee|charge|commission|service chg|svc chg)\b", re.I)
_INTEREST = re.compile(r"\binterest\b|\bint\.? cr\b", re.I)


def reconcile(
    ledger: Ledger, account: str, lines: list[StatementLine], run_id: str, period_end: date | None = None
) -> ReconResult:
    _ensure(ledger)
    store_statement(ledger, lines)
    cash = [r for r in ledger.cash_lines(account) if not r["reversed_by"] and not r["reverses"]]
    ledger_items = [
        {
            "ref": f"{r['entry_id']}#{r['line_no']}",
            "amount": r["debit"] - r["credit"],
            "date": date.fromisoformat(r["entry_date"]),
            "reference": r["reference"] or "",
            "description": r["description"],
            "currency": r["currency"],
        }
        for r in cash
    ]
    open_ledger = {i["ref"]: i for i in ledger_items}
    open_stmt = {s.id: s for s in lines}
    matches: list[Match] = []

    def take(sid: str, refs: list[str], rule: str) -> None:
        matches.append(Match(sid, refs, rule))
        open_stmt.pop(sid, None)
        for r in refs:
            open_ledger.pop(r, None)

    # 1. reference + amount
    for s in list(open_stmt.values()):
        if not s.reference:
            continue
        cands = [
            i
            for i in open_ledger.values()
            if i["amount"] == s.amount and s.reference and s.reference in (i["reference"], i["description"])
        ]
        if len(cands) >= 1:
            take(
                s.id,
                [sorted(cands, key=lambda i: abs((i["date"] - s.value_date).days))[0]["ref"]],
                "reference+amount",
            )
    # 2. amount + date window, unique
    for s in list(open_stmt.values()):
        cands = [
            i
            for i in open_ledger.values()
            if i["amount"] == s.amount and abs(i["date"] - s.value_date) <= DATE_WINDOW
        ]
        if len(cands) == 1:
            take(s.id, [cands[0]["ref"]], "amount+date")
    # 3. one statement line = sum of 2-3 ledger lines in the window (bulk settlement)
    for s in list(open_stmt.values()):
        pool = [
            i
            for i in open_ledger.values()
            if abs(i["date"] - s.value_date) <= DATE_WINDOW and (i["amount"] > 0) == (s.amount > 0)
        ][:12]
        found = None
        for k in (2, 3):
            for combo in itertools.combinations(pool, k):
                if sum(i["amount"] for i in combo) == s.amount:
                    found = combo
                    break
            if found:
                break
        if found:
            take(s.id, [i["ref"] for i in found], f"many-to-one({len(found)})")

    breaks: list[Break] = []
    n = itertools.count(1)
    end = period_end or max((s.value_date for s in lines), default=date.today())
    matched_refs = {r for m in matches for r in m.ledger_refs}

    # 4. same reference, different amount -> amount difference (FX, partial, keying error)
    for s in list(open_stmt.values()):
        same = [i for i in open_ledger.values() if s.reference and s.reference == i["reference"]]
        if len(same) == 1:
            i = same[0]
            breaks.append(
                Break(
                    f"BRK-{run_id[-6:]}-{next(n):03d}",
                    "amount_difference",
                    s.amount - i["amount"],
                    s.currency,
                    s.value_date.isoformat(),
                    s.id,
                    i["ref"],
                    "amount_difference",
                    {
                        "statement_amount": s.amount,
                        "ledger_amount": i["amount"],
                        "reference": s.reference,
                        "counterparty": s.counterparty,
                        "statement_text": s.description,
                    },
                )
            )
            open_stmt.pop(s.id)
            open_ledger.pop(i["ref"])

    for s in open_stmt.values():
        hint = "unknown"
        if s.amount < 0 and _FEE.search(s.description):
            hint = "bank_fee"
        elif s.amount > 0 and _INTEREST.search(s.description):
            hint = "interest"
        breaks.append(
            Break(
                f"BRK-{run_id[-6:]}-{next(n):03d}",
                "statement_only",
                s.amount,
                s.currency,
                s.value_date.isoformat(),
                s.id,
                None,
                hint,
                {"reference": s.reference, "counterparty": s.counterparty, "statement_text": s.description},
            )
        )
    for i in open_ledger.values():
        hint = "unknown"
        twins = [
            j
            for j in ledger_items
            if j["ref"] != i["ref"]
            and j["amount"] == i["amount"]
            and j["reference"]
            and j["reference"] == i["reference"]
            and j["ref"] in matched_refs
        ]
        if twins:
            hint = "duplicate_posting"
        elif (end - i["date"]).days <= 2:
            hint = "timing"
        breaks.append(
            Break(
                f"BRK-{run_id[-6:]}-{next(n):03d}",
                "ledger_only",
                i["amount"],
                i["currency"],
                i["date"].isoformat(),
                None,
                i["ref"],
                hint,
                {
                    "reference": i["reference"],
                    "ledger_description": i["description"],
                    "duplicate_of": twins[0]["ref"] if twins else None,
                    "days_before_period_end": (end - i["date"]).days,
                },
            )
        )

    with ledger.db:
        ledger.db.executemany(
            "INSERT OR REPLACE INTO breaks (id, run_id, account, kind, amount, currency, value_date, "
            "statement_line_id, ledger_ref, hint, evidence, status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    b.id,
                    run_id,
                    account,
                    b.kind,
                    b.amount,
                    b.currency,
                    b.value_date,
                    b.statement_line_id,
                    b.ledger_ref,
                    b.hint,
                    json.dumps(b.evidence),
                    b.status,
                )
                for b in breaks
            ],
        )
    return ReconResult(
        run_id, account, matches, breaks, sum(s.amount for s in lines), ledger.balance(account)
    )


def open_breaks(ledger: Ledger, run_id: str | None = None) -> list[dict]:
    _ensure(ledger)
    sql = "SELECT * FROM breaks WHERE status = 'open'"
    args: list = []
    if run_id:
        sql += " AND run_id = ?"
        args.append(run_id)
    return [
        dict(r) | {"evidence": json.loads(r["evidence"] or "{}")}
        for r in ledger.db.execute(sql + " ORDER BY id", args)
    ]


def get_break(ledger: Ledger, break_id: str) -> dict | None:
    _ensure(ledger)
    r = ledger.db.execute("SELECT * FROM breaks WHERE id = ?", (break_id,)).fetchone()
    return None if r is None else dict(r) | {"evidence": json.loads(r["evidence"] or "{}")}


def set_break_status(ledger: Ledger, break_id: str, status: str, resolution: str) -> None:
    with ledger.db:
        ledger.db.execute(
            "UPDATE breaks SET status = ?, resolution = ? WHERE id = ?", (status, resolution, break_id)
        )


def as_dict(b: Break) -> dict:
    return asdict(b)
