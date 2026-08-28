"""FastAPI dependency wiring."""

from __future__ import annotations

from fastapi import Request

from src.container import Container
from src.core.bus import CommandBus, QueryBus


def get_container(request: Request) -> Container:
    return request.app.state.container


def get_commands(request: Request) -> CommandBus:
    return request.app.state.container.commands


def get_queries(request: Request) -> QueryBus:
    return request.app.state.container.queries
