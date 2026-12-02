"""Append-only, hash-chained audit log (JSON Lines).

Each record carries the SHA-256 of the previous record, so deleting or editing any line breaks the chain.
`verify()` re-walks the file and reports the first broken link.
"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GENESIS = "0" * 64


def _digest(record: dict[str, Any]) -> str:
    body = json.dumps(record, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


class AuditLog:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._last = GENESIS
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self._last = json.loads(line)["hash"]

    def write(self, event: str, run_id: str | None = None, **data: Any) -> dict[str, Any]:
        with self._lock:
            rec = {
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "event": event,
                "run_id": run_id,
                "data": data,
                "prev": self._last,
            }
            rec["hash"] = _digest(rec)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, default=str) + "\n")
            self._last = rec["hash"]
            return rec

    def records(self, run_id: str | None = None) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out = [json.loads(x) for x in self.path.read_text(encoding="utf-8").splitlines() if x.strip()]
        return [r for r in out if run_id is None or r.get("run_id") == run_id]


def verify(path: str | Path) -> list[str]:
    """Empty list = chain intact."""
    prev, problems = GENESIS, []
    p = Path(path)
    if not p.exists():
        return [f"{p} not found"]
    for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        rec = json.loads(line)
        h = rec.pop("hash", None)
        if rec.get("prev") != prev:
            problems.append(f"line {n}: chain broken (record removed or reordered)")
        if _digest(rec) != h:
            problems.append(f"line {n}: record altered")
        prev = h
    return problems
