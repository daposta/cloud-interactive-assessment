"""Money handling.

Every amount in this service is an integer number of kobo (1 naira = 100 kobo).
Floating point never touches a monetary value: binary floats cannot represent
0.10 exactly, and an airtime vendor that loses a fraction of a kobo per vend
loses real money at volume.
"""

from __future__ import annotations

from dataclasses import dataclass

KOBO_PER_NAIRA = 100


class MoneyError(ValueError):
    """Raised when an amount is not a usable monetary value."""


@dataclass(frozen=True, slots=True, order=True)
class Money:
    """A non-negative amount of Nigerian naira, stored as integer kobo."""

    kobo: int

    def __post_init__(self) -> None:
        if not isinstance(self.kobo, int) or isinstance(self.kobo, bool):
            raise MoneyError(
                f"amount must be an int number of kobo, got {type(self.kobo).__name__}"
            )
        if self.kobo < 0:
            raise MoneyError(f"amount may not be negative, got {self.kobo} kobo")

    # -- constructors ----------------------------------------------------
    @classmethod
    def zero(cls) -> Money:
        return cls(0)

    @classmethod
    def from_naira(cls, naira: int) -> Money:
        if not isinstance(naira, int) or isinstance(naira, bool):
            raise MoneyError("naira amount must be a whole number")
        return cls(naira * KOBO_PER_NAIRA)

    # -- arithmetic ------------------------------------------------------
    def __add__(self, other: Money) -> Money:
        return Money(self.kobo + other.kobo)

    def __sub__(self, other: Money) -> Money:
        # Money is non-negative by construction, so this raises rather than
        # silently producing a negative balance.
        return Money(self.kobo - other.kobo)

    def __bool__(self) -> bool:
        return self.kobo != 0

    # -- presentation ----------------------------------------------------
    @property
    def naira(self) -> str:
        """Human-readable naira string. Presentation only - never arithmetic."""
        sign = "-" if self.kobo < 0 else ""
        whole, part = divmod(abs(self.kobo), KOBO_PER_NAIRA)
        return f"{sign}{whole}.{part:02d}"

    def __str__(self) -> str:
        return f"NGN {self.naira}"

    def __repr__(self) -> str:
        return f"Money(kobo={self.kobo})"
