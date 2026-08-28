"""Logging built for the three-in-the-morning case.

The question someone will actually ask is "what happened to vend
vnd_9f3a...?", and they will ask it of a log file, at night, without having read
this codebase. So:

* **Every line carries its context.** ``vend_id``, ``agent_id``,
  ``client_reference`` and ``request_id`` are bound once, near the edge, and
  attached automatically to everything logged underneath - including inside the
  detached operator call, because asyncio copies the context when a task is
  created. One ``grep vnd_9f3a`` returns the whole story in order.

* **JSON in production, prose in a terminal.** ``LOG_FORMAT=json`` emits one
  object per line for a log aggregator; ``text`` stays readable while
  developing. Same fields either way.

* **Lifecycle lines are filterable.** Every step in a vend's life carries
  ``vend_id=`` and a ``vend_event=`` naming the step. Access-log lines mention a
  vend only inside ``path=``, so ``grep 'vend_id=vnd_9f3a'`` returns the
  narrative and nothing else. In JSON mode the same filter is
  ``jq 'select(.vend_id == "vnd_9f3a")'``.

* **MSISDNs are masked.** A log file is read by more people than the audit API
  is, and a subscriber's phone number is not needed to diagnose a vend - the
  vend id and client reference are. The unmasked number stays available through
  ``/vends/{id}/audit``, which is an ops surface rather than a file on disk.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

#: Fields attached to every record emitted inside the current context.
#: Defaults to None rather than {} so no caller can mutate a shared dict; every
#: write replaces the mapping, which is also what makes it safe across tasks.
_context: ContextVar[dict[str, Any] | None] = ContextVar("log_context", default=None)


def _fields() -> dict[str, Any]:
    return _context.get() or {}


#: Standard LogRecord attributes, so the formatters can find the extras.
_RESERVED = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
    "taskName",
}


@contextmanager
def bound(**fields: Any) -> Iterator[None]:
    """Attach fields to every log line emitted inside this block.

    Nested binds merge rather than replace, so an inner ``bound(vend_id=...)``
    keeps the outer ``request_id``.
    """
    token = _context.set({**_fields(), **{k: v for k, v in fields.items() if v is not None}})
    try:
        yield
    finally:
        _context.reset(token)


def bind(**fields: Any) -> None:
    """Attach fields for the remainder of the current context.

    Used where there is no natural block to wrap - a background task that learns
    its vend id partway through, for example.
    """
    _context.set({**_fields(), **{k: v for k, v in fields.items() if v is not None}})


def current_context() -> dict[str, Any]:
    return dict(_fields())


def mask_msisdn(msisdn: str | None) -> str | None:
    """``2348031234567`` -> ``234803***4567``. Identifiable, not disclosable."""
    if not msisdn:
        return msisdn
    if len(msisdn) < 8:
        return "*" * len(msisdn)
    return f"{msisdn[:6]}***{msisdn[-4:]}"


class ContextFilter(logging.Filter):
    """Copies the bound context onto each record so formatters can see it."""

    def filter(self, record: logging.LogRecord) -> bool:
        for key, value in _fields().items():
            if not hasattr(record, key):
                setattr(record, key, value)
        return True


def _extras(record: logging.LogRecord) -> dict[str, Any]:
    """Fields to render alongside the message.

    None is dropped rather than printed. ``failure_shape=None`` on a successful
    vend is noise, and noise is what stops people reading logs.
    """
    return {
        k: v
        for k, v in record.__dict__.items()
        if k not in _RESERVED and not k.startswith("_") and v is not None
    }


class JsonFormatter(logging.Formatter):
    """One JSON object per line, for anything that indexes logs."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        payload.update(_extras(record))
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


class TextFormatter(logging.Formatter):
    """Readable in a terminal, with the same context fields appended."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)-7s %(name)-28s | %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        extras = _extras(record)
        if extras:
            base += "  " + " ".join(f"{k}={v}" for k, v in sorted(extras.items()))
        if record.exc_info:
            base += "\n" + self.formatException(record.exc_info)
            record.exc_text = None
        return base


def configure_logging(level: str = "INFO", fmt: str = "text") -> None:
    """Install the root handler. Safe to call more than once."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if fmt.lower() == "json" else TextFormatter())
    handler.addFilter(ContextFilter())

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level.upper())

    # uvicorn's own access log duplicates our request log, without the context.
    logging.getLogger("uvicorn.access").disabled = True
    for noisy in ("httpx", "httpcore", "aiosqlite"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
