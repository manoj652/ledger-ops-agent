"""Model backends behind one interface.

* ClaudeBackend  - Claude through the Anthropic SDK (Messages API, tool use, server-side refusal fallbacks).
* OfflineBackend - a deterministic reconciler that speaks the same tool-use protocol. It makes the demo, the
  tests and the CI evals run without an API key, and serves as the baseline the live model is scored against.
* ScriptedBackend - replays fixed turns; used to test guardrails against a misbehaving model.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Protocol

# Anthropic list prices per million tokens (input, output) for cost accounting in run reports.
PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}
DEFAULT_MODEL = "claude-opus-5-5"


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class ModelTurn:
    content: list[Any]  # appended unchanged as the assistant message (keeps thinking blocks intact)
    tool_calls: list[ToolCall]
    text: str
    stop_reason: str
    model: str
    usage: dict[str, int] = field(default_factory=dict)
    request_id: str | None = None


class ModelBackend(Protocol):
    name: str

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn: ...


# --------------------------------------------------------------------------- Claude
class ClaudeBackend:
    name = "claude"

    def __init__(self, model: str | None = None, effort: str = "high"):
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover - optional extra
            raise RuntimeError('pip install "ledger-ops-agent[claude]" to use the Claude backend') from e
        self.client = anthropic.Anthropic()  # ANTHROPIC_API_KEY, or an `ant auth login` profile
        self.model = model or os.environ.get("LEDGEROPS_MODEL", DEFAULT_MODEL)
        self.effort = effort

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        resp = self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=system,
            messages=messages,
            tools=tools,
            cache_control={"type": "ephemeral"},  # stable system prompt + tool list are reused every turn
            output_config={"effort": self.effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # on a policy decline the API re-runs the request on a fallback model
        )
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"]
        text = "\n".join(b.text for b in resp.content if b.type == "text")
        u = resp.usage
        usage = {
            "input_tokens": u.input_tokens,
            "output_tokens": u.output_tokens,
            "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
        }
        return ModelTurn(
            list(resp.content),
            calls,
            text,
            resp.stop_reason or "end_turn",
            resp.model,
            usage,
            getattr(resp, "_request_id", None),
        )


# --------------------------------------------------------------------------- offline reconciler
def _last_results(messages: list[dict]) -> dict[str, Any]:
    """tool_use_id -> parsed JSON result of the most recent user turn."""
    last = messages[-1]
    out: dict[str, Any] = {}
    if last["role"] == "user" and isinstance(last["content"], list):
        for blk in last["content"]:
            if isinstance(blk, dict) and blk.get("type") == "tool_result":
                try:
                    out[blk["tool_use_id"]] = (json.loads(blk["content"]), bool(blk.get("is_error")))
                except (TypeError, json.JSONDecodeError):
                    out[blk["tool_use_id"]] = ({}, True)
    return out


class OfflineBackend:
    """Rule-based reconciler with the same tool-use protocol as Claude. Deterministic by design."""

    name = "offline"
    model = "offline-reconciler"

    def __init__(self) -> None:
        self.step = 0
        self.pending: dict[str, str] = {}  # tool_use_id -> break_id for write calls
        self.accounts: dict[str, str] = {}
        self.statement_end: date | None = None
        self.breaks: dict[str, dict] = {}
        self.outcomes: dict[str, str] = {}

    def _turn(self, text: str, calls: list[tuple[str, str, dict]], stop: str = "tool_use") -> ModelTurn:
        content: list[dict] = [{"type": "text", "text": text}]
        tc = []
        for cid, name, inp in calls:
            content.append({"type": "tool_use", "id": cid, "name": name, "input": inp})
            tc.append(ToolCall(cid, name, inp))
        return ModelTurn(
            content, tc, text, stop if tc else "end_turn", self.model, {"input_tokens": 0, "output_tokens": 0}
        )

    def _account(self, *words: str) -> str | None:
        for code, name in self.accounts.items():
            if any(w in name.lower() for w in words):
                return code
        return None

    def _plan(self, b: dict) -> tuple[str, dict] | None:
        bid, hint, kind = b["break_id"], b["hint"], b["kind"]
        amt = b["amount"].lstrip("-")
        neg = b["amount"].startswith("-")
        cash = self.accounts.get("__cash__")
        if (
            hint == "bank_fee"
            and kind == "statement_only"
            and neg
            and (fee := self._account("fee", "charge"))
        ):
            return "propose_adjustment", {
                "break_id": bid,
                "description": "Bank charges per statement",
                "lines": [{"account": fee, "debit": amt}, {"account": cash, "credit": amt}],
                "rationale": f"Statement-only debit of {amt} {b['currency']} classified as a bank fee from the "
                "statement narrative; no matching ledger posting exists.",
            }
        if hint == "interest" and kind == "statement_only" and not neg and (inc := self._account("interest")):
            return "propose_adjustment", {
                "break_id": bid,
                "description": "Interest credited by bank",
                "lines": [{"account": cash, "debit": amt}, {"account": inc, "credit": amt}],
                "rationale": f"Statement-only credit of {amt} {b['currency']} identified as bank interest; "
                "it is not yet recorded in the ledger.",
            }
        if hint == "amount_difference" and (fx := self._account("fx", "foreign exchange", "rounding")):
            ev = b["evidence"]
            led = abs(int(ev.get("ledger_amount") or 0))
            diff_minor = abs(int(ev.get("statement_amount", 0)) - int(ev.get("ledger_amount", 0)))
            if led and diff_minor * 100 <= led:  # within 1%: FX / rounding difference
                lines = (
                    [{"account": fx, "debit": amt}, {"account": cash, "credit": amt}]
                    if neg
                    else [{"account": cash, "debit": amt}, {"account": fx, "credit": amt}]
                )
                return "propose_adjustment", {
                    "break_id": bid,
                    "description": "FX difference on settled payment",
                    "lines": lines,
                    "rationale": f"Same reference settled for a different amount; the {amt} {b['currency']} "
                    "difference is within 1% of the original, consistent with FX conversion.",
                }
        if hint == "duplicate_posting" and b["ledger_ref"]:
            return "propose_reversal", {
                "break_id": bid,
                "entry_id": b["ledger_ref"].split("#")[0],
                "rationale": f"Ledger line {b['ledger_ref']} duplicates {b['evidence'].get('duplicate_of')} "
                "(same reference and amount), and the bank shows only one movement.",
            }
        if hint == "timing" and kind == "ledger_only" and self.statement_end:
            return "mark_timing_difference", {
                "break_id": bid,
                "expected_clear_date": (self.statement_end + timedelta(days=2)).isoformat(),
                "rationale": "Posted in the last days of the period; typical clearing lag, no action needed yet.",
            }
        return None

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        self.step += 1
        if self.step == 1:
            return self._turn(
                "Starting reconciliation review.",
                [
                    ("t-sum", "get_reconciliation_summary", {}),
                    ("t-acc", "list_adjustment_accounts", {}),
                    ("t-brk", "list_open_breaks", {}),
                ],
            )
        res = _last_results(messages)
        if self.step == 2:
            summary = res.get("t-sum", ({}, True))[0]
            accts = res.get("t-acc", ({}, True))[0]
            self.statement_end = (
                date.fromisoformat(summary["statement_end"]) if summary.get("statement_end") else None
            )
            self.accounts = {a["code"]: a["name"] for a in accts.get("adjustment_accounts", [])}
            self.accounts["__cash__"] = accts.get("cash_account")
            calls = []
            for i, b in enumerate(res.get("t-brk", ({}, True))[0].get("breaks", [])):
                self.breaks[b["break_id"]] = b
                plan = self._plan(b)
                name, inp = (
                    plan
                    if plan
                    else (
                        "escalate",
                        {
                            "break_id": b["break_id"],
                            "reason": f"Cause not determinable from evidence (kind={b['kind']}, hint={b['hint']}, "
                            f"amount={b['amount']} {b['currency']}); needs investigation.",
                        },
                    )
                )
                cid = f"t-{i:03d}"
                self.pending[cid] = b["break_id"]
                calls.append((cid, name, inp))
            if not calls:
                return self._turn("No open breaks: the account reconciles.", [], "end_turn")
            return self._turn(f"Working {len(calls)} break(s).", calls)
        # step >= 3: escalate anything a guardrail refused, then finish
        retry = []
        for cid, (payload, is_err) in res.items():
            bid = self.pending.pop(cid, None)
            if bid is None:
                continue
            if is_err and not cid.startswith("t-esc"):
                retry.append(
                    (
                        f"t-esc-{len(retry):03d}",
                        "escalate",
                        {
                            "break_id": bid,
                            "reason": f"Automated fix refused by policy: {payload.get('error', 'error')}",
                        },
                    )
                )
            self.outcomes[bid] = "error" if is_err else "ok"
        for cid, _, inp in retry:
            self.pending[cid] = inp["break_id"]
        if retry:
            return self._turn("Escalating breaks the policy would not let me fix.", retry)
        done = sum(1 for v in self.outcomes.values() if v == "ok")
        return self._turn(
            f"Reconciliation review complete: {done} of {len(self.breaks)} break(s) actioned. "
            "Proposals are waiting for checker approval.",
            [],
            "end_turn",
        )


# --------------------------------------------------------------------------- scripted (tests)
class ScriptedBackend:
    """Replays fixed tool calls turn by turn, e.g. a model that tries to break the rules."""

    name = "scripted"
    model = "scripted"

    def __init__(self, turns: list[list[tuple[str, dict]]], final_text: str = "done"):
        self.turns, self.final_text, self.i = turns, final_text, 0

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        if self.i >= len(self.turns):
            return ModelTurn(
                [{"type": "text", "text": self.final_text}], [], self.final_text, "end_turn", self.model
            )
        calls = [ToolCall(f"s{self.i}-{k}", name, inp) for k, (name, inp) in enumerate(self.turns[self.i])]
        self.i += 1
        content = [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls]
        return ModelTurn(content, calls, "", "tool_use", self.model)


def cost_usd(model: str, usage: dict[str, int]) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return round((usage.get("input_tokens", 0) * pin + usage.get("output_tokens", 0) * pout) / 1e6, 4)
