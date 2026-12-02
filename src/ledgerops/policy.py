"""Guardrails the agent cannot talk its way around. Checked in code on every proposal."""

from __future__ import annotations

from dataclasses import dataclass, field

from .ledger import Entry, Ledger, LedgerError
from .money import fmt


@dataclass
class Policy:
    # Largest adjustment the agent may *propose* (approval is still required); above it the agent must escalate.
    max_proposal_minor: dict[str, int] = field(default_factory=lambda: {"*": 5_000_00})
    max_proposals_per_run: int = 25
    # Amount differences above this share of the ledger amount are never auto-explained as FX/rounding.
    max_amount_difference_pct: float = 1.0
    # The agent may only use tools on this list (anything else is refused and logged).
    allowed_tools: tuple[str, ...] = (
        "get_reconciliation_summary",
        "list_open_breaks",
        "get_break",
        "search_ledger",
        "list_adjustment_accounts",
        "propose_adjustment",
        "propose_reversal",
        "mark_timing_difference",
        "escalate",
    )

    def limit(self, currency: str) -> int:
        return self.max_proposal_minor.get(currency.upper(), self.max_proposal_minor["*"])


class PolicyViolation(ValueError):
    def __init__(self, rule: str, message: str):
        super().__init__(f"[{rule}] {message}")
        self.rule = rule


def check_adjustment(
    policy: Policy, ledger: Ledger, entry: Entry, brk: dict, cash_account: str, proposals_so_far: int
) -> None:
    """Raises PolicyViolation if the proposed adjusting entry may not be created."""
    if brk is None:
        raise PolicyViolation("POL-BREAK", "proposal must reference an open break")
    if brk["status"] != "open":
        raise PolicyViolation("POL-BREAK", f"break {brk['id']} is {brk['status']}, not open")
    if proposals_so_far >= policy.max_proposals_per_run:
        raise PolicyViolation("POL-RATE", f"more than {policy.max_proposals_per_run} proposals in one run")
    try:
        currency = ledger.validate(entry)  # balanced, single currency, accounts exist, period open
    except LedgerError as e:
        raise PolicyViolation("POL-LEDGER", str(e)) from e
    if currency != brk["currency"]:
        raise PolicyViolation(
            "POL-CURRENCY", f"entry currency {currency} != break currency {brk['currency']}"
        )
    cash_lines = [ln for ln in entry.lines if ln.account == cash_account]
    other = [ln for ln in entry.lines if ln.account != cash_account]
    if not cash_lines:
        raise PolicyViolation("POL-CASH", f"an adjusting entry for a cash break must hit {cash_account}")
    for ln in other:
        acct = ledger.account(ln.account)
        if not acct["adjustable"]:
            raise PolicyViolation(
                "POL-ACCOUNT", f"{ln.account} ({acct['name']}) is not an approved adjustment account"
            )
    cash_effect = sum(ln.debit - ln.credit for ln in cash_lines)
    expected = brk["amount"] if brk["kind"] in ("statement_only", "amount_difference") else -brk["amount"]
    if cash_effect != expected:
        raise PolicyViolation(
            "POL-AMOUNT",
            f"cash effect {fmt(cash_effect, currency)} does not equal the break "
            f"amount {fmt(expected, currency)}",
        )
    if abs(cash_effect) > policy.limit(currency):
        raise PolicyViolation(
            "POL-LIMIT",
            f"{fmt(abs(cash_effect), currency)} is above the agent's proposal limit "
            f"{fmt(policy.limit(currency), currency)}: escalate instead",
        )
    if brk["kind"] == "amount_difference":
        ledger_amt = abs(brk["evidence"].get("ledger_amount") or 0)
        if ledger_amt and abs(brk["amount"]) * 100 > ledger_amt * policy.max_amount_difference_pct:
            raise PolicyViolation(
                "POL-DIFF",
                f"difference is more than {policy.max_amount_difference_pct}% of the "
                "original amount: escalate instead",
            )
