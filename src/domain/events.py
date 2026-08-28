"""Domain events.

Every state change and every naira movement emits an event. The event log is
append-only and is what the read models are projected from - the query side of
CQRS never reads the write tables directly.

The log is also the audit trail. For a service that is accountable for other
people's money, "why is this vend in this state?" must be answerable from
storage alone, without re-running any code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class EventType(str, Enum):
    AGENT_REGISTERED = "AGENT_REGISTERED"
    FLOAT_CREDITED = "FLOAT_CREDITED"
    VEND_SUBMITTED = "VEND_SUBMITTED"
    VEND_DISPATCHING = "VEND_DISPATCHING"
    VEND_DELIVERED = "VEND_DELIVERED"
    VEND_FAILED = "VEND_FAILED"
    VEND_OUTCOME_UNKNOWN = "VEND_OUTCOME_UNKNOWN"
    # We answered the subscriber before the operator answered us.
    VEND_DEADLINE_EXCEEDED = "VEND_DEADLINE_EXCEEDED"
    VEND_PARKED_FOR_REVIEW = "VEND_PARKED_FOR_REVIEW"
    RECONCILE_ATTEMPTED = "RECONCILE_ATTEMPTED"


@dataclass(frozen=True, slots=True)
class DomainEvent:
    type: EventType
    aggregate_id: str
    payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.aggregate_id:
            raise ValueError("domain event requires an aggregate id")
