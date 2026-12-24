"""Non-blocking waits for observatory sequences."""

import asyncio
import math
from collections.abc import Callable
from datetime import UTC, datetime


def _validate_seconds(seconds: float) -> None:
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("Expected finite non-negative seconds")


async def wait_delay(seconds: float) -> None:
    """Wait for elapsed time independently of wall clock changes."""
    _validate_seconds(seconds)
    await asyncio.sleep(seconds)


async def wait_until(target: datetime) -> None:
    """Wait for a dated instant, including when a session crosses midnight."""
    if target.utcoffset() is None:
        raise ValueError("An explicit time zone is required")
    instant = target.astimezone(UTC)
    while (remaining := (instant - datetime.now(UTC)).total_seconds()) > 0:
        await asyncio.sleep(min(remaining, 1.0))


async def wait_condition(
    read: Callable[[], bool | None],
    *,
    timeout: float,
    require_transition: bool = False,
    interval: float = 0.5,
) -> None:
    """Poll a non-blocking cache. Return None from read for stale or lost data.

    A new transition requires a confirmed false observation before true.
    """
    _validate_seconds(timeout)
    _validate_seconds(interval)
    if not interval or not timeout:
        raise ValueError("Timeout and interval must be positive")
    armed = not require_transition
    async with asyncio.timeout(timeout):
        while True:
            state = read()
            if state is False:
                armed = True
            elif state is True and armed:
                return
            await asyncio.sleep(interval)
