"""REST API + a minimal approval queue page. The API exposes approval, never direct posting."""

from __future__ import annotations

from html import escape
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from . import approvals
from .agent import default_paths
from .audit import AuditLog, verify
from .ledger import Ledger
from .money import fmt
from .recon import open_breaks


class Decision(BaseModel):
    approver: str = Field(min_length=2, max_length=80)
    note: str = Field("", max_length=500)


def create_app(home: str | Path) -> FastAPI:
    db, audit_path = default_paths(home)
    ledger, audit = Ledger(db), AuditLog(audit_path)
    app = FastAPI(title="ledger-ops-agent", version="0.1.0")

    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "audit_chain_intact": not verify(audit_path)}

    @app.get("/breaks")
    def breaks() -> list[dict]:
        return open_breaks(ledger)

    @app.get("/proposals")
    def proposals(status: str | None = "pending") -> list[dict]:
        return approvals.list_(ledger, status)

    @app.post("/proposals/{pid}/approve")
    def approve(pid: str, d: Decision) -> dict:
        try:
            return {"posted_entry": approvals.approve(ledger, pid, d.approver, audit, d.note)}
        except approvals.ApprovalError as e:
            raise HTTPException(409, str(e)) from e

    @app.post("/proposals/{pid}/reject")
    def reject(pid: str, d: Decision) -> dict:
        try:
            approvals.reject(ledger, pid, d.approver, audit, d.note)
        except approvals.ApprovalError as e:
            raise HTTPException(409, str(e)) from e
        return {"status": "rejected"}

    @app.get("/audit")
    def audit_log(run_id: str | None = None) -> list[dict]:
        return audit.records(run_id)

    @app.get("/", response_class=HTMLResponse)
    def queue() -> str:
        rows = "".join(
            f"<tr><td>{escape(p['id'])}</td><td>{escape(p['kind'])}</td><td>{escape(p['break_id'])}</td>"
            f"<td class=n>{escape(fmt(p['amount'], p['currency']))}</td><td>{escape(p['rationale'])}</td>"
            f"<td><code>{escape(' / '.join(_line(x, p['currency']) for x in p['payload'].get('lines', [])) or p['payload'].get('entry_id', ''))}</code></td></tr>"
            for p in approvals.list_(ledger, "pending")
        )
        return _PAGE.replace("{rows}", rows or "<tr><td colspan=6>No proposals waiting.</td></tr>")

    return app


def _line(x: dict, cur: str) -> str:
    return f"{'Dr' if x['debit'] else 'Cr'} {x['account']} {fmt(x['debit'] or x['credit'], cur)}"


_PAGE = """<!doctype html><html><head><meta charset=utf-8><title>Approval queue</title>
<style>body{font:14px system-ui;margin:32px;color:#14171c}table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid #e3e6eb;padding:8px;text-align:left;vertical-align:top}.n{text-align:right}
code{font-size:12px}</style></head><body><h1>Proposals awaiting a checker</h1>
<p>The agent proposed these; nothing has posted. Approve with <code>POST /proposals/{id}/approve</code>
or <code>ledgerops approve</code>.</p>
<table><tr><th>Id</th><th>Kind</th><th>Break</th><th class=n>Amount</th><th>Rationale</th><th>Entry</th></tr>{rows}</table>
</body></html>"""
