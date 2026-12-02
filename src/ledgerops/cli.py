"""`ledgerops` command line: run the agent, approve its proposals, watch an inbox, run evals."""

from __future__ import annotations

import json
import os
import shutil
import time
from datetime import date
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import __version__, approvals
from .agent import RunReport, default_paths, run
from .audit import AuditLog, verify
from .ledger import Ledger
from .model import ClaudeBackend, ModelBackend, OfflineBackend
from .money import fmt
from .statements import read_statement

app = typer.Typer(
    add_completion=False, no_args_is_help=True, help="AI reconciliation agent with maker-checker approval."
)
console = Console()

HOME = typer.Option(
    Path(os.environ.get("LEDGEROPS_HOME", ".ledgerops")),
    "--home",
    help="Data folder (ledger.db, audit.jsonl)",
)
OFFLINE = typer.Option(False, "--offline", help="Use the deterministic offline reconciler instead of Claude.")


def _backend(offline: bool) -> ModelBackend:
    if offline:
        return OfflineBackend()
    return ClaudeBackend()


def _open(home: Path) -> tuple[Ledger, AuditLog]:
    db, audit = default_paths(home)
    return Ledger(db), AuditLog(audit)


def _print_report(rep: RunReport) -> None:
    r = rep.recon
    console.print(
        f"\n[bold]{rep.run_id}[/]  matched {r['matched']} · breaks {r['breaks']} · model {rep.model} · "
        f"turns {rep.turns} · cost ${rep.cost_usd:.4f}"
    )
    t = Table(header_style="bold", show_lines=False)
    for col in ("break", "action", "proposal"):
        t.add_column(col)
    for a in rep.actions:
        t.add_row(
            a["break_id"],
            a["action"] + (" (harness)" if a.get("by") == "harness" else ""),
            a.get("proposal", ""),
        )
    console.print(t)
    if rep.violations:
        console.print(f"[yellow]{len(rep.violations)} action(s) blocked by policy[/]")
    pend = [p for p in rep.proposals if p["status"] == "pending"]
    if pend:
        console.print(
            f"[bold]{len(pend)} proposal(s) await a checker:[/] " + ", ".join(p["id"] for p in pend)
        )
        console.print("  approve with: [bold]ledgerops approve PR-… --approver <name>[/]")
    if rep.final_text:
        console.print(f"\n[dim]{rep.final_text}[/]")


@app.callback()
def main(version: bool = typer.Option(False, "--version", is_eager=True)) -> None:
    if version:
        console.print(f"ledgerops {__version__}")
        raise typer.Exit()


@app.command()
def demo(
    home: Path = HOME,
    offline: bool = OFFLINE,
    reset: bool = typer.Option(True, help="Start from a fresh ledger."),
) -> None:
    """Build the sample month (8 planted breaks) and let the agent work it."""
    from .sample import CASH, PERIOD_END, build_ledger, statement

    if reset and home.exists():
        shutil.rmtree(home)
    db, audit_path = default_paths(home)
    ledger = build_ledger(str(db))
    rep = run(ledger, CASH, statement(), _backend(offline), AuditLog(audit_path), period_end=PERIOD_END)
    _print_report(rep)
    (home / "last_run.json").write_text(json.dumps(rep.to_dict(), indent=2, default=str), encoding="utf-8")


@app.command()
def seed(home: Path = HOME) -> None:
    """Create the sample ledger (chart of accounts + November postings) without running the agent."""
    from .sample import build_ledger

    if home.exists():
        shutil.rmtree(home)
    db, _ = default_paths(home)
    build_ledger(str(db))
    console.print(f"[green]seeded[/] {db}  (cash account 1010)")


@app.command("run")
def run_cmd(
    statement_file: Path = typer.Argument(..., exists=True),
    account: str = typer.Option(..., "--account"),
    home: Path = HOME,
    offline: bool = OFFLINE,
    period_end: str | None = None,
) -> None:
    """Reconcile one statement file (CSV or camt.053 XML) against the ledger."""
    ledger, audit = _open(home)
    lines = read_statement(statement_file, account)
    rep = run(
        ledger,
        account,
        lines,
        _backend(offline),
        audit,
        period_end=date.fromisoformat(period_end) if period_end else None,
    )
    _print_report(rep)


@app.command()
def watch(
    inbox: Path = typer.Argument(..., help="Folder that receives statement files"),
    account: str = typer.Option(..., "--account"),
    home: Path = HOME,
    offline: bool = OFFLINE,
    interval: int = typer.Option(30, help="Seconds between scans"),
    once: bool = False,
) -> None:
    """Automation: reconcile every statement file dropped into INBOX, then move it to INBOX/processed."""
    done = inbox / "processed"
    done.mkdir(parents=True, exist_ok=True)
    while True:
        for f in sorted(p for p in inbox.iterdir() if p.is_file() and p.suffix.lower() in (".csv", ".xml")):
            console.print(f"[bold]new statement[/] {f.name}")
            ledger, audit = _open(home)
            rep = run(ledger, account, read_statement(f, account), _backend(offline), audit)
            _print_report(rep)
            shutil.move(str(f), done / f.name)
        if once:
            return
        time.sleep(interval)


@app.command()
def proposals(
    home: Path = HOME, status: str | None = typer.Option("pending", help="pending | posted | rejected | all")
) -> None:
    """List proposals waiting for (or past) checker decisions."""
    ledger, _ = _open(home)
    rows = approvals.list_(ledger, None if status == "all" else status)
    t = Table(header_style="bold")
    for col in ("id", "kind", "break", "amount", "status", "maker", "rationale"):
        t.add_column(col)
    for p in rows:
        t.add_row(
            p["id"],
            p["kind"],
            p["break_id"],
            fmt(p["amount"], p["currency"]),
            p["status"],
            p["maker"],
            p["rationale"][:70],
        )
    console.print(t)


@app.command()
def approve(
    proposal_id: str,
    approver: str = typer.Option(..., "--approver", help="Your name (the checker)"),
    note: str = "",
    home: Path = HOME,
) -> None:
    """Checker approves a proposal; only now does the entry post."""
    ledger, audit = _open(home)
    try:
        entry = approvals.approve(ledger, proposal_id, approver, audit, note)
    except approvals.ApprovalError as e:
        console.print(f"[red]refused:[/] {e}")
        raise typer.Exit(1) from None
    console.print(f"[green]posted {entry}[/] for {proposal_id} (checker {approver})")


@app.command()
def reject(
    proposal_id: str,
    approver: str = typer.Option(..., "--approver"),
    note: str = typer.Option(..., "--note"),
    home: Path = HOME,
) -> None:
    """Checker rejects a proposal; the break re-opens."""
    ledger, audit = _open(home)
    try:
        approvals.reject(ledger, proposal_id, approver, audit, note)
    except approvals.ApprovalError as e:
        console.print(f"[red]refused:[/] {e}")
        raise typer.Exit(1) from None
    console.print(f"rejected {proposal_id}")


@app.command("verify-audit")
def verify_audit(home: Path = HOME) -> None:
    """Check the hash chain of the audit log."""
    problems = verify(default_paths(home)[1])
    if problems:
        for p in problems:
            console.print(f"[red]✘[/] {p}")
        raise typer.Exit(1)
    console.print("[green]✔ audit chain intact[/]")


@app.command("eval")
def eval_cmd(
    live: bool = typer.Option(False, "--live", help="Also score Claude (needs API credentials)."),
    out: Path = typer.Option(Path("reports/eval"), "--out"),
) -> None:
    """Score the agent on the planted-break month (offline always; Claude with --live)."""
    from .evals import markdown, run_eval, save

    results = [run_eval(OfflineBackend(), out / "offline")]
    if live:
        results.append(run_eval(ClaudeBackend(), out / "claude"))
    save(results, out)
    console.print(markdown(results))
    if not all(r.passed for r in results):
        raise typer.Exit(1)


@app.command()
def serve(home: Path = HOME, host: str = "127.0.0.1", port: int = 8000) -> None:
    """Approval queue web app (FastAPI)."""
    import uvicorn

    from .api import create_app

    uvicorn.run(create_app(home), host=host, port=port)


if __name__ == "__main__":  # pragma: no cover
    app()
