"""Command and query buses.

CQRS here means a hard split, not just naming:

* A **command** changes state. It is handled inside one database transaction,
  emits domain events, and returns only an acknowledgement - an id and a status,
  never a projection.
* A **query** never changes state. It reads the projections built from the event
  log and never touches the write tables.

The buses are deliberately thin. They give one registration point per message
type, a place to hang cross-cutting concerns (logging, and later metrics or
retries), and a composition root that makes every dependency explicit.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol, TypeVar

logger = logging.getLogger(__name__)


class Command:
    """Marker base for state-changing messages."""


class Query:
    """Marker base for read-only messages."""


TCommand = TypeVar("TCommand", bound=Command)
TQuery = TypeVar("TQuery", bound=Query)
TResult = TypeVar("TResult")


class CommandHandler(Protocol):
    async def handle(self, command: Any) -> Any: ...


class QueryHandler(Protocol):
    async def handle(self, query: Any) -> Any: ...


class HandlerNotRegistered(RuntimeError):
    pass


class _Bus:
    _kind = "message"

    def __init__(self) -> None:
        self._handlers: dict[type, Any] = {}

    def register(self, message_type: type, handler: Any) -> None:
        if message_type in self._handlers:
            raise RuntimeError(
                f"{self._kind} {message_type.__name__} already has a handler; "
                "exactly one handler per message type"
            )
        self._handlers[message_type] = handler

    def _resolve(self, message: Any) -> Any:
        handler = self._handlers.get(type(message))
        if handler is None:
            raise HandlerNotRegistered(
                f"no handler registered for {self._kind} {type(message).__name__}"
            )
        return handler

    @property
    def registered(self) -> list[str]:
        return sorted(t.__name__ for t in self._handlers)


class CommandBus(_Bus):
    _kind = "command"

    async def dispatch(self, command: Command) -> Any:
        handler = self._resolve(command)
        logger.debug("dispatching %s", type(command).__name__)
        return await handler.handle(command)


class QueryBus(_Bus):
    _kind = "query"

    async def ask(self, query: Query) -> Any:
        handler = self._resolve(query)
        logger.debug("asking %s", type(query).__name__)
        return await handler.handle(query)
