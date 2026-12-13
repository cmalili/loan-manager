"""Late fee helper (test pull request for the PR review agent; never merge)."""

from __future__ import annotations

LATE_FEE_RATE = 0.10


def late_fee(amount: float) -> float:
    """One-time late fee: 10% of the unpaid installment amount."""
    return round(amount * LATE_FEE_RATE, 2)
