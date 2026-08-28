"""Background reconciliation sweeper.

Runs for the lifetime of the process, waking on an interval to resolve whatever
is eligible. It is intentionally boring: all the judgement lives in
ReconcileVendHandler, and this only handles scheduling and staying alive.

The loop must never die. A sweeper that exits on its first unexpected exception
leaves money in suspense indefinitely, and nothing else in the system is
watching for that.
"""

from __future__ import annotations

import asyncio
import logging

from src.application.commands.reconcile import ReconcileDue, ReconcileDueHandler

logger = logging.getLogger(__name__)


def _tally(results: list[dict]) -> dict[str, int]:
    """Counts by action, so one line says what a sweep actually did."""
    tally: dict[str, int] = {}
    for r in results:
        action = r.get("action", "unknown")
        tally[action] = tally.get(action, 0) + 1
    return tally


class ReconciliationWorker:
    def __init__(self, handler: ReconcileDueHandler, *, interval_seconds: int) -> None:
        self._handler = handler
        self._interval = interval_seconds
        self._task: asyncio.Task | None = None
        self._stopping = asyncio.Event()

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping.clear()
        self._task = asyncio.create_task(self._run(), name="reconciliation-worker")
        logger.info("reconciliation worker started (every %ss)", self._interval)

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stopping.set()
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        finally:
            self._task = None
        logger.info("reconciliation worker stopped")

    async def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                result = await self._handler.handle(ReconcileDue())
                if result["examined"]:
                    logger.info(
                        "reconciliation sweep complete",
                        extra={
                            "examined": result["examined"],
                            "actions": _tally(result["results"]),
                        },
                    )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the loop must outlive any single failure
                logger.exception("reconciliation sweep failed; continuing")

            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self._interval)
            except TimeoutError:
                continue
