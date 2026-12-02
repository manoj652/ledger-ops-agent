"""Immutable double-entry ledger on SQLite.

Rules enforced here, not by the agent:
* every entry balances (sum of debits == sum of credits, per currency);
* posted entries are never updated or deleted; corrections are reversing entries;
* idempotency keys make every posting safe to retry;
* closed periods reject new postings.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from .money import fmt

ACCOUNT_TYPES = ("asset", "liability", "equity", "income", "expense")

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
  code TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT NOT NULL, currency TEXT NOT NULL,
  is_cash INTEGER NOT NULL DEFAULT 0, adjustable INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS entries (
  id TEXT PRIMARY KEY, entry_date TEXT NOT NULL, description TEXT NOT NULL,
  idempotency_key TEXT NOT NULL UNIQUE, source TEXT NOT NULL, reverses TEXT,
  created_at TEXT NOT NULL, created_by TEXT NOT NULL, approved_by TEXT
);
CREATE TABLE IF NOT EXISTS lines (
  entry_id TEXT NOT NULL REFERENCES entries(id), line_no INTEGER NOT NULL,
  account_code TEXT NOT NULL REFERENCES accounts(code), debit INTEGER NOT NULL DEFAULT 0,
  credit INTEGER NOT NULL DEFAULT 0, currency TEXT NOT NULL, reference TEXT, memo TEXT,
  PRIMARY KEY (entry_id, line_no),
  CHECK (debit >= 0 AND credit >= 0 AND (debit = 0 OR credit = 0) AND debit + credit > 0)
);
CREATE TABLE IF NOT EXISTS closed_periods (period TEXT PRIMARY KEY);
CREATE TRIGGER IF NOT EXISTS lines_immutable_u BEFORE UPDATE ON lines
  BEGIN SELECT RAISE(ABORT, 'ledger lines are immutable'); END;
CREATE TRIGGER IF NOT EXISTS lines_immutable_d BEFORE DELETE ON lines
  BEGIN SELECT RAISE(ABORT, 'ledger lines are immutable'); END;
CREATE TRIGGER IF NOT EXISTS entries_immutable_d BEFORE DELETE ON entries
  BEGIN SELECT RAISE(ABORT, 'ledger entries are immutable'); END;
"""


class LedgerError(ValueError):
    pass


@dataclass
class Line:
    account: str
    debit: int = 0
    credit: int = 0
    reference: str | None = None
    memo: str | None = None


@dataclass
class Entry:
    entry_date: date
    description: str
    lines: list[Line]
    idempotency_key: str
    source: str = "manual"
    reverses: str | None = None
    meta: dict = field(default_factory=dict)


class Ledger:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)

    # ------------------------------------------------------------------ accounts
    def add_account(
        self, code: str, name: str, type_: str, currency: str, is_cash: bool = False, adjustable: bool = False
    ) -> None:
        if type_ not in ACCOUNT_TYPES:
            raise LedgerError(f"account type must be one of {ACCOUNT_TYPES}")
        self.db.execute(
            "INSERT INTO accounts VALUES (?,?,?,?,?,?)",
            (code, name, type_, currency.upper(), int(is_cash), int(adjustable)),
        )
        self.db.commit()

    def account(self, code: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM accounts WHERE code = ?", (code,)).fetchone()
        if row is None:
            raise LedgerError(f"unknown account {code}")
        return row

    def accounts(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM accounts ORDER BY code").fetchall()

    # ------------------------------------------------------------------ posting
    def close_period(self, period: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO closed_periods VALUES (?)", (period,))
        self.db.commit()

    def is_closed(self, d: date) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM closed_periods WHERE period = ?", (d.strftime("%Y-%m"),)
            ).fetchone()
            is not None
        )

    def validate(self, e: Entry) -> str:
        """Returns the entry currency; raises LedgerError on any rule breach."""
        if len(e.lines) < 2:
            raise LedgerError("an entry needs at least two lines")
        if self.is_closed(e.entry_date):
            raise LedgerError(f"period {e.entry_date:%Y-%m} is closed")
        currencies = set()
        for ln in e.lines:
            acct = self.account(ln.account)
            currencies.add(acct["currency"])
            if ln.debit < 0 or ln.credit < 0 or (ln.debit and ln.credit) or not (ln.debit or ln.credit):
                raise LedgerError(f"line on {ln.account}: exactly one of debit/credit must be positive")
            if not isinstance(ln.debit, int) or not isinstance(ln.credit, int):
                raise LedgerError("amounts must be integer minor units")
        if len(currencies) != 1:
            raise LedgerError(f"entry mixes currencies {sorted(currencies)}")
        dr, cr = sum(ln.debit for ln in e.lines), sum(ln.credit for ln in e.lines)
        cur = currencies.pop()
        if dr != cr:
            raise LedgerError(f"entry does not balance: debits {fmt(dr, cur)} != credits {fmt(cr, cur)}")
        return cur

    def post(self, e: Entry, created_by: str, approved_by: str | None = None) -> str:
        existing = self.db.execute(
            "SELECT id FROM entries WHERE idempotency_key = ?", (e.idempotency_key,)
        ).fetchone()
        if existing:
            return existing["id"]  # safe retry: same key, same entry, posted once
        cur = self.validate(e)
        n = self.db.execute("SELECT COUNT(*) FROM entries").fetchone()[0] + 1
        entry_id = f"JE-{n:06d}"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.db:
            self.db.execute(
                "INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    entry_id,
                    e.entry_date.isoformat(),
                    e.description,
                    e.idempotency_key,
                    e.source,
                    e.reverses,
                    now,
                    created_by,
                    approved_by,
                ),
            )
            self.db.executemany(
                "INSERT INTO lines VALUES (?,?,?,?,?,?,?,?)",
                [
                    (entry_id, i + 1, ln.account, ln.debit, ln.credit, cur, ln.reference, ln.memo)
                    for i, ln in enumerate(e.lines)
                ],
            )
        return entry_id

    def reverse(
        self, entry_id: str, entry_date: date, reason: str, created_by: str, approved_by: str | None = None
    ) -> str:
        orig = self.db.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
        if orig is None:
            raise LedgerError(f"unknown entry {entry_id}")
        if self.db.execute("SELECT 1 FROM entries WHERE reverses = ?", (entry_id,)).fetchone():
            raise LedgerError(f"{entry_id} is already reversed")
        lines = [
            Line(
                r["account_code"],
                debit=r["credit"],
                credit=r["debit"],
                reference=r["reference"],
                memo=f"reversal of {entry_id}",
            )
            for r in self.entry_lines(entry_id)
        ]
        return self.post(
            Entry(
                entry_date,
                f"Reversal of {entry_id}: {reason}",
                lines,
                idempotency_key=f"reverse:{entry_id}",
                source="reversal",
                reverses=entry_id,
            ),
            created_by,
            approved_by,
        )

    # ------------------------------------------------------------------ queries
    def entry(self, entry_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()

    def entry_lines(self, entry_id: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM lines WHERE entry_id = ? ORDER BY line_no", (entry_id,)
        ).fetchall()

    def balance(self, account: str, as_of: date | None = None) -> int:
        """Debit-positive balance in minor units."""
        sql = (
            "SELECT COALESCE(SUM(l.debit - l.credit), 0) FROM lines l JOIN entries e ON e.id = l.entry_id "
            "WHERE l.account_code = ?"
        )
        args: list = [account]
        if as_of:
            sql += " AND e.entry_date <= ?"
            args.append(as_of.isoformat())
        return int(self.db.execute(sql, args).fetchone()[0])

    def cash_lines(
        self, account: str, start: date | None = None, end: date | None = None
    ) -> list[sqlite3.Row]:
        sql = (
            "SELECT l.*, e.entry_date, e.description, e.reverses, "
            "(SELECT r.id FROM entries r WHERE r.reverses = e.id) AS reversed_by "
            "FROM lines l JOIN entries e ON e.id = l.entry_id WHERE l.account_code = ?"
        )
        args: list = [account]
        if start:
            sql += " AND e.entry_date >= ?"
            args.append(start.isoformat())
        if end:
            sql += " AND e.entry_date <= ?"
            args.append(end.isoformat())
        return self.db.execute(sql + " ORDER BY e.entry_date, l.entry_id, l.line_no", args).fetchall()

    def trial_balance(self) -> dict[str, int]:
        rows = self.db.execute("SELECT currency, SUM(debit) d, SUM(credit) c FROM lines GROUP BY currency")
        return {r["currency"]: int(r["d"] - r["c"]) for r in rows}
