from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable
from contextvars import ContextVar
from typing import TypeVar

import aioimaplib
from aioimaplib.aioimaplib import IMAP4ClientProtocol

from mcp_email_server.log import logger


def ignore_connection_loss(_: Exception | None) -> None:
    return None


class ProviderCallTrace:
    def __init__(self, operation: str) -> None:
        self.operation = operation
        self.stage = "none"
        self.connection_lost = False
        self._started = time.monotonic()

    def watch_imap(self, imap: aioimaplib.IMAP4 | aioimaplib.IMAP4_SSL) -> None:
        self.stage = "connect"
        protocol = imap.protocol
        if not isinstance(protocol, IMAP4ClientProtocol):
            return
        execute = protocol.execute

        async def execute_with_stage(command: aioimaplib.Command, scrub: str | None = None) -> aioimaplib.Response:
            if command.name == "LOGOUT":
                protocol.conn_lost_cb = ignore_connection_loss
            else:
                self.stage = command.name.lower()
            return await execute(command, scrub)  # pyright: ignore[reportArgumentType]

        protocol.execute = execute_with_stage
        protocol.conn_lost_cb = self._record_connection_loss

    def _record_connection_loss(self, _: Exception | None) -> None:
        self.connection_lost = True

    def log_failure(self, error: Exception) -> None:
        original = error.__context__ if isinstance(error, ConnectionError) and error.__context__ else error
        logger.warning(
            f"Provider failure operation={self.operation} error={type(original).__name__} stage={self.stage} "
            f"connection_lost={self.connection_lost} elapsed_seconds={time.monotonic() - self._started:.2f}"
        )


_current_trace: ContextVar[ProviderCallTrace | None] = ContextVar("provider_call_trace", default=None)


def begin_provider_call(operation: str) -> ProviderCallTrace:
    trace = ProviderCallTrace(operation)
    _current_trace.set(trace)
    return trace


def current_provider_call() -> ProviderCallTrace | None:
    return _current_trace.get()


ProviderResultT = TypeVar("ProviderResultT")


async def await_provider_call(operation: Awaitable[ProviderResultT], timeout_seconds: float) -> ProviderResultT:
    try:
        async with asyncio.timeout(timeout_seconds):
            return await operation
    except TimeoutError as exc:
        trace = current_provider_call()
        if trace is not None:
            trace.log_failure(exc)
        raise
