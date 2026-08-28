"""Human resolution of vends the machine could not settle.

A vend in MANUAL_REVIEW is still holding an agent's money in suspense. Someone
with access to the operator's own reporting has to say what actually happened.
This command is how that judgement enters the system - attributed, audited, and
running through exactly the same money movements as an automatic resolution.

It deliberately cannot resolve a vend that is not parked. If the reconciler is
still working on something, a human overriding it mid-flight would race the
sweeper for the same naira.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.application.commands.outcomes import ResolutionPolicy, apply_outcome
from src.application.ports.operator import OperatorOutcome
from src.core.bus import Command
from src.core.errors import InvalidStateTransition, ValidationError
from src.domain.vend import VendStatus
from src.infrastructure.db.session import session_scope
from src.infrastructure.repositories import vends as vends_repo


@dataclass(frozen=True, slots=True)
class ResolveVendManually(Command):
    vend_id: str
    resolution: str  # "DELIVERED" or "FAILED"
    actor: str
    note: str


class ResolveVendManuallyHandler:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def handle(self, command: ResolveVendManually) -> dict:
        resolution = (command.resolution or "").strip().upper()
        if resolution not in {"DELIVERED", "FAILED"}:
            raise ValidationError("resolution must be DELIVERED or FAILED")
        if not command.actor.strip():
            raise ValidationError("actor is required - manual resolutions are attributed")
        if not command.note.strip():
            raise ValidationError("note is required - record the evidence this decision rests on")

        async with session_scope(self._sessionmaker) as session:
            row = await vends_repo.get(session, command.vend_id)
            status = VendStatus(row.status)

            if status is not VendStatus.MANUAL_REVIEW:
                raise InvalidStateTransition(
                    f"only vends in MANUAL_REVIEW can be resolved by hand; "
                    f"vend {row.id} is {status.value}",
                    vend_id=row.id,
                    current=status.value,
                )

            detail = f"manual resolution by {command.actor}: {command.note}"
            outcome = (
                OperatorOutcome.delivered(
                    operator_reference=row.operator_reference or "manual",
                    detail=detail,
                )
                if resolution == "DELIVERED"
                else OperatorOutcome.failed(code="manual_resolution", detail=detail)
            )

            row = await apply_outcome(
                session,
                row,
                outcome,
                source=f"manual:{command.actor}",
                # A manual resolution is always definitive, so the policy is
                # never consulted - it only governs the UNKNOWN path.
                policy=ResolutionPolicy(max_attempts=0),
            )
            return {"vend_id": row.id, "status": row.status, "resolved_by": command.actor}
