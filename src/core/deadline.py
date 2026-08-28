"""Request deadlines.

The gateway in front of this service gives us eight seconds. That budget belongs
to the subscriber, not to the operator: whatever the operator is doing, the
subscriber gets an answer and keeps their session.

A Deadline is started when a request arrives and is spent by everything that
follows - validation, the ledger write, and finally the wait on the operator.
Measuring from arrival rather than from the operator call means slow local work
eats into our own budget instead of the subscriber's, which is the correct way
round.

Uses the event loop's monotonic clock, so it is immune to wall-clock jumps.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Deadline:
    """A point in monotonic time by which we must answer the subscriber."""

    expires_at: float
    budget_seconds: float

    @classmethod
    def start(cls, budget_seconds: float) -> Deadline:
        if budget_seconds <= 0:
            raise ValueError("deadline budget must be positive")
        return cls(
            expires_at=asyncio.get_running_loop().time() + budget_seconds,
            budget_seconds=budget_seconds,
        )

    def remaining(self) -> float:
        """Seconds left. Never negative - an expired deadline has zero left."""
        return max(0.0, self.expires_at - asyncio.get_running_loop().time())

    @property
    def expired(self) -> bool:
        return self.remaining() == 0.0

    def spent(self) -> float:
        return self.budget_seconds - self.remaining()
