"""Application error taxonomy.

These map onto HTTP status codes at the API edge. The distinction that matters
most for a vending service is between a client mistake (4xx, do not retry
unchanged) and an operator/infrastructure problem (5xx or a deferred outcome).
"""

from __future__ import annotations


class AppError(Exception):
    """Base for every error this service raises deliberately."""

    status_code: int = 500
    code: str = "internal_error"

    def __init__(self, message: str, **context: object) -> None:
        super().__init__(message)
        self.message = message
        self.context = context


# -- client errors -------------------------------------------------------
class ValidationError(AppError):
    status_code = 422
    code = "validation_error"


class Unauthorized(AppError):
    """No API key, or the wrong one.

    401 rather than 403: the caller has not proved who they are, as opposed to
    having proved it and been refused.
    """

    status_code = 401
    code = "unauthorized"


class AgentNotFound(AppError):
    status_code = 404
    code = "agent_not_found"


class VendNotFound(AppError):
    status_code = 404
    code = "vend_not_found"


class InsufficientFloat(AppError):
    """The agent does not have enough float to cover the vend."""

    status_code = 402
    code = "insufficient_float"


class IdempotencyConflict(AppError):
    """Same idempotency key replayed with a materially different request body.

    Returning the original result here would be a lie, and executing the new
    body would double-spend the key. The only honest answer is a conflict.
    """

    status_code = 409
    code = "idempotency_conflict"


class InvalidStateTransition(AppError):
    """A vend was asked to move to a state its current state does not allow."""

    status_code = 409
    code = "invalid_state_transition"


class ConcurrentTransition(AppError):
    """Another writer resolved this vend first.

    Not a failure: it means the compare-and-set guard did its job. Callers treat
    it as "somebody else already handled this" and leave the books alone.
    """

    status_code = 409
    code = "concurrent_transition"


# -- ledger errors -------------------------------------------------------
class LedgerImbalance(AppError):
    """A transfer's debits did not equal its credits. Never post it."""

    status_code = 500
    code = "ledger_imbalance"


# Note: there are deliberately no operator error classes here. An operator that
# times out, returns 500, or answers with nonsense is not an exceptional
# condition in this service - it is an *outcome*, modelled as OperatorOutcome in
# the port. Raising for it would let a caller accidentally treat "we do not
# know" as "it failed", which is the one mistake this design exists to prevent.
