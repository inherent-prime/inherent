"""Logging configuration."""

import functools
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Concatenate, ParamSpec, TypeVar

import structlog
from inh_contracts.events import coerce_correlation_id

_P = ParamSpec("_P")
_R = TypeVar("_R")
_S = TypeVar("_S")

# Real service modes — any of these means a running deployment, so logs should
# be JSON. The prod default is 'worker', which was previously (wrongly) excluded
# and emitted console output, breaking Loki/Promtail field queries (#40).
_PRODUCTION_SERVICE_MODES = frozenset({"standalone", "api", "worker", "migrate", "bootstrap"})


def _is_production_env() -> bool:
    """Whether to emit JSON logs (production) vs human console (development)."""
    if os.getenv("NODE_ENV", "").lower() == "production":
        return True
    return os.getenv("SERVICE_MODE", "") in _PRODUCTION_SERVICE_MODES


def setup_logging(level: str = "INFO") -> None:
    """Setup structured logging.

    Uses JSON output in production (for Loki/Promtail ingestion) and
    human-readable console output in development.
    """
    log_level = getattr(logging, level.upper(), logging.INFO)
    is_production = _is_production_env()

    # Configure standard library logging
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=log_level,
    )

    # Shared processors for context and metadata
    shared_processors = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.StackInfoRenderer(),
        structlog.dev.set_exc_info,
        structlog.processors.TimeStamper(fmt="iso"),
    ]

    if is_production:
        # JSON output for Loki/Promtail — all context fields become queryable
        shared_processors.append(structlog.processors.JSONRenderer())
    else:
        # Human-readable output for local development
        shared_processors.append(structlog.dev.ConsoleRenderer())

    structlog.configure(
        processors=shared_processors,  # type: ignore[arg-type]
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )


@contextmanager
def correlation_log_context(message: object) -> Iterator[None]:
    """Bind an MQ message's ``correlation_id`` into every log line (#411).

    The public API puts its request's correlation id on each event it
    publishes. Binding it here, for exactly as long as one message is being
    handled, lets one id find that request's log lines in both services.
    Reads the raw dict (not the validated model) so a poison message's
    dead-letter log carries it too. A missing or unusable id binds nothing,
    and the previous context is restored on exit, so nothing leaks into the
    next message handled by the same consumer task.
    """
    raw = message.get("correlation_id") if isinstance(message, dict) else None
    correlation_id = coerce_correlation_id(raw)
    if correlation_id is None:
        yield
        return
    with structlog.contextvars.bound_contextvars(correlation_id=correlation_id):
        yield


def logs_bound_to_message_correlation_id(
    handler: Callable[Concatenate[_S, dict, _P], Awaitable[_R]],
) -> Callable[Concatenate[_S, dict, _P], Awaitable[_R]]:
    """Decorate an MQ message handler method with ``correlation_log_context``."""

    @functools.wraps(handler)
    async def wrapper(self: _S, message: dict, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        with correlation_log_context(message):
            return await handler(self, message, *args, **kwargs)

    return wrapper
