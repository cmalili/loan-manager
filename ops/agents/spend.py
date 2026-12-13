"""Model prices and the weekly spending cap.

Every model call is paid for before it is made: the agent reserves the call's
worst case (all input uncached, every output token used) in a ledger file, and
the reservation is refused if it would take the last 7 days over the cap.
After the call, the actual cost replaces the reservation. A call that never
reports its cost (a timeout, say) keeps its reservation: the cap errs on the
safe side. The ledger is shared by every agent of this Linux user and locked
while it is read and written. Amounts are Decimal, never float.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

WINDOW_S = 7 * 24 * 3600
MILLION = Decimal(1_000_000)


@dataclass(frozen=True)
class Prices:
    """USD per million tokens. Reasoning tokens are billed as output."""

    input: Decimal
    cached: Decimal
    output: Decimal

    def cost(
        self, input_tokens: int, cached_tokens: int, output_tokens: int
    ) -> Decimal:
        fresh = max(0, input_tokens - cached_tokens)
        total = (
            fresh * self.input
            + cached_tokens * self.cached
            + output_tokens * self.output
        )
        return total / MILLION


# OpenAI's published prices in December 2026. Check them when changing models;
# LM_OPS_MODEL_PRICES overrides them.
KNOWN_PRICES: dict[str, Prices] = {
    "gpt-6.1-terra": Prices(Decimal("1.00"), Decimal("0.05"), Decimal("5.00")),
    "gpt-6.2-sol": Prices(Decimal("2.00"), Decimal("0.10"), Decimal("10.00")),
    "gpt-6-luna": Prices(Decimal("0.10"), Decimal("0.01"), Decimal("0.50")),
    "gpt-5.4-mini": Prices(Decimal("0.75"), Decimal("0.075"), Decimal("4.50")),
}


class BudgetExceeded(Exception):
    def __init__(self, message: str, spent: Decimal, cap: Decimal) -> None:
        super().__init__(message)
        self.spent, self.cap = spent, cap


def usd(amount: Decimal) -> str:
    return f"${amount.quantize(Decimal('0.0001'))}"


class SpendLedger:
    def __init__(
        self, path: Path, weekly_cap: Decimal, clock: Callable[[], float] = time.time
    ) -> None:
        self.path = path
        self.cap = weekly_cap
        self._clock = clock

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _entries(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        entries = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue  # a torn line from a crash: ignore it
        return entries

    def _append(self, entry: dict[str, Any]) -> None:
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as out:
            out.write(json.dumps(entry, sort_keys=True) + "\n")

    def _total(self, entries: list[dict[str, Any]]) -> Decimal:
        since = self._clock() - WINDOW_S
        reserved: dict[str, Decimal] = {}
        spent: dict[str, Decimal] = {}
        for entry in entries:
            if entry.get("ts", 0) < since:
                continue
            amount = Decimal(entry.get("usd", "0"))
            if entry.get("kind") == "reserve":
                reserved[entry["id"]] = amount
            elif entry.get("kind") == "spend":
                spent[entry["id"]] = amount
        pending = sum((a for i, a in reserved.items() if i not in spent), Decimal(0))
        return sum(spent.values(), Decimal(0)) + pending

    def spent(self) -> Decimal:
        """Spent (and still reserved) in the last 7 days."""
        with self._locked():
            return self._total(self._entries())

    def reserve(self, amount: Decimal, **details: Any) -> str:
        """Reserve a call's worst case, or raise BudgetExceeded."""
        with self._locked():
            entries = self._entries()
            self._prune(entries)
            spent = self._total(entries)
            if spent + amount > self.cap:
                raise BudgetExceeded(
                    f"The weekly model budget would be exceeded: {usd(spent)} of "
                    f"{usd(self.cap)} used in the last 7 days, and this call may cost "
                    f"up to {usd(amount)}.",
                    spent,
                    self.cap,
                )
            reservation = uuid.uuid4().hex[:12]
            self._append(
                {
                    "ts": round(self._clock(), 3),
                    "kind": "reserve",
                    "id": reservation,
                    "usd": str(amount),
                    **details,
                }
            )
            return reservation

    def settle(self, reservation: str, amount: Decimal, **details: Any) -> None:
        """The call's actual cost (0 if the API refused it before doing any work)."""
        with self._locked():
            self._append(
                {
                    "ts": round(self._clock(), 3),
                    "kind": "spend",
                    "id": reservation,
                    "usd": str(amount),
                    **details,
                }
            )

    def _prune(self, entries: list[dict[str, Any]]) -> None:
        """Drop lines older than the window once the file gets long (lock held)."""
        if len(entries) < 2000:
            return
        since = self._clock() - WINDOW_S - 24 * 3600
        keep = [e for e in entries if e.get("ts", 0) >= since]
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.writelines(json.dumps(e, sort_keys=True) + "\n" for e in keep)
        os.replace(tmp, self.path)
