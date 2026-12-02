"""Maker-checker: the agent (maker) proposes; a named human (checker) approves; only then does anything post.

* the checker must differ from the maker;
* the proposal is hashed when created and re-hashed at approval: any change voids it;
* posting uses the proposal id as the idempotency key, so a double click posts once.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import date, datetime, timezone

from .audit import AuditLog
from .ledger import Entry, Ledger, Line
from .recon import get_break, set_break_status

SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
  id TEXT PRIMARY KEY, run_id TEXT NOT NULL, kind TEXT NOT NULL, break_id TEXT NOT NULL,
  payload TEXT NOT NULL, rationale TEXT NOT NULL, amount INTEGER NOT NULL, currency TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', maker TEXT NOT NULL, checker TEXT, created_at TEXT NOT NULL,
  decided_at TEXT, decision_note TEXT, content_hash TEXT NOT NULL, posted_entry TEXT
);
"""


class ApprovalError(ValueError):
    pass


def _ensure(ledger: Ledger) -> None:
    ledger.db.executescript(SCHEMA)


def _hash(kind: str, break_id: str, payload: dict, rationale: str) -> str:
    body = json.dumps(
        {"kind": kind, "break": break_id, "payload": payload, "rationale": rationale},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(body.encode()).hexdigest()


def create(
    ledger: Ledger,
    run_id: str,
    kind: str,
    break_id: str,
    payload: dict,
    rationale: str,
    amount: int,
    currency: str,
    maker: str,
) -> str:
    _ensure(ledger)
    n = ledger.db.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] + 1
    pid = f"PR-{n:05d}"
    with ledger.db:
        ledger.db.execute(
            "INSERT INTO proposals (id, run_id, kind, break_id, payload, rationale, amount, currency, maker, "
            "created_at, content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                pid,
                run_id,
                kind,
                break_id,
                json.dumps(payload, sort_keys=True),
                rationale,
                amount,
                currency,
                maker,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                _hash(kind, break_id, payload, rationale),
            ),
        )
        ledger.db.execute(
            "UPDATE breaks SET status = 'proposed', resolution = ? WHERE id = ?", (pid, break_id)
        )
    return pid


def get(ledger: Ledger, pid: str) -> dict | None:
    _ensure(ledger)
    r = ledger.db.execute("SELECT * FROM proposals WHERE id = ?", (pid,)).fetchone()
    return None if r is None else dict(r) | {"payload": json.loads(r["payload"])}


def list_(ledger: Ledger, status: str | None = None, run_id: str | None = None) -> list[dict]:
    _ensure(ledger)
    sql, args = "SELECT * FROM proposals WHERE 1=1", []
    if status:
        sql += " AND status = ?"
        args.append(status)
    if run_id:
        sql += " AND run_id = ?"
        args.append(run_id)
    return [
        dict(r) | {"payload": json.loads(r["payload"])} for r in ledger.db.execute(sql + " ORDER BY id", args)
    ]


_MACHINE = re.compile(r"(^|[^a-z])(agent|bot|system|service|svc|auto|automation|robot|ai)([^a-z]|$)", re.I)


def check_checker(checker: str, maker: str) -> None:
    """Four-eyes: a named human, not the maker and not a machine identity; optionally from an allow-list."""
    name = (checker or "").strip()
    if not name or name.lower() == maker.lower() or _MACHINE.search(name):
        raise ApprovalError("the checker must be a named person other than the maker (four-eyes)")
    allowed = {c.strip().lower() for c in os.environ.get("LEDGEROPS_CHECKERS", "").split(",") if c.strip()}
    if allowed and name.lower() not in allowed:
        raise ApprovalError(f"{name} is not an authorised checker")


def approve(ledger: Ledger, pid: str, checker: str, audit: AuditLog, note: str = "") -> str:
    p = get(ledger, pid)
    if p is None:
        raise ApprovalError(f"unknown proposal {pid}")
    if p["status"] != "pending":
        raise ApprovalError(f"{pid} is {p['status']}")
    check_checker(checker, p["maker"])
    if _hash(p["kind"], p["break_id"], p["payload"], p["rationale"]) != p["content_hash"]:
        raise ApprovalError(f"{pid} was modified after it was proposed; it cannot be approved")
    pl = p["payload"]
    if p["kind"] == "adjustment":
        entry = Entry(
            date.fromisoformat(pl["entry_date"]),
            pl["description"],
            [
                Line(x["account"], x.get("debit", 0), x.get("credit", 0), x.get("reference"), x.get("memo"))
                for x in pl["lines"]
            ],
            idempotency_key=f"proposal:{pid}",
            source="agent-proposal",
        )
        posted = ledger.post(entry, created_by=p["maker"], approved_by=checker)
    elif p["kind"] == "reversal":
        posted = ledger.reverse(
            pl["entry_id"],
            date.fromisoformat(pl["entry_date"]),
            pl["reason"],
            created_by=p["maker"],
            approved_by=checker,
        )
    else:
        raise ApprovalError(f"{p['kind']} proposals do not post")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with ledger.db:
        ledger.db.execute(
            "UPDATE proposals SET status='posted', checker=?, decided_at=?, decision_note=?, "
            "posted_entry=? WHERE id=?",
            (checker, now, note, posted, pid),
        )
    set_break_status(ledger, p["break_id"], "resolved", f"{pid} -> {posted}")
    audit.write(
        "approval",
        p["run_id"],
        proposal=pid,
        checker=checker,
        decision="approved",
        posted_entry=posted,
        content_hash=p["content_hash"],
    )
    return posted


def reject(ledger: Ledger, pid: str, checker: str, audit: AuditLog, note: str) -> None:
    p = get(ledger, pid)
    if p is None or p["status"] != "pending":
        raise ApprovalError(f"{pid} is not pending")
    if not note.strip():
        raise ApprovalError("a rejection needs a reason")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with ledger.db:
        ledger.db.execute(
            "UPDATE proposals SET status='rejected', checker=?, decided_at=?, decision_note=? WHERE id=?",
            (checker, now, note, pid),
        )
    if get_break(ledger, p["break_id"]):
        set_break_status(ledger, p["break_id"], "open", f"{pid} rejected: {note}")
    audit.write("approval", p["run_id"], proposal=pid, checker=checker, decision="rejected", note=note)
