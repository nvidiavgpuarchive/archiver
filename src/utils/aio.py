"""asyncio helpers shared by the downloader, uploader and workers."""

import asyncio
import time
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

import aiohttp


async def gather_or_cancel(*awaitables: Awaitable[Any]) -> list[Any]:
    """
    Like asyncio.gather, but if one awaitable fails the others are cancelled
    (and awaited) before the error is re-raised, so nothing keeps running in
    the background.
    """
    tasks = [asyncio.ensure_future(a) for a in awaitables]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def run_until_shutdown(
    coro: Coroutine[Any, Any, Any], shutdown: asyncio.Event
) -> Any | None:
    """
    Run `coro`, but stop early if `shutdown` is set.
    Returns the coroutine's result, or None if it was cancelled by the shutdown.
    """
    work = asyncio.create_task(coro)
    shutdown_wait = asyncio.create_task(shutdown.wait())

    done, pending = await asyncio.wait(
        {work, shutdown_wait}, return_when=asyncio.FIRST_COMPLETED
    )
    for task in pending:
        task.cancel()

    return work.result() if work in done else None


async def is_link_alive(
    url: str,
    timeout: int = 10,
    proxy: str | None = None,
    cookies: dict[str, str] | None = None,
) -> bool:
    """True if a HEAD request to `url` (following redirects) returns 200."""
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout), cookies=cookies
        ) as session:
            async with session.head(url, allow_redirects=True, proxy=proxy) as resp:
                return resp.status == 200
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return False


class AdaptiveLimit:
    """
    A concurrency limit that backs off when the server says it's overloaded
    and creeps back up while it isn't:

        limit = AdaptiveLimit(32, on_change=log)
        async with limit:          # waits while `current` requests are in flight
            ...
        limit.slow_down()          # the server asked us to slow down

    slow_down() cuts the limit by a quarter (at most once per `cooldown`
    seconds, since one overload makes many requests fail at once). Every
    `grow_after` seconds without a slow-down, the limit grows by one, up to
    `maximum`. Lowering it doesn't interrupt requests already in flight.
    set_maximum() changes the maximum and starts again from it.
    """

    def __init__(
        self,
        maximum: int,
        minimum: int = 2,
        cooldown: float = 30.0,
        grow_after: float = 120.0,
        on_change: Callable[[int, int], None] | None = None,
    ) -> None:
        self.maximum = maximum
        self._floor = minimum
        self.minimum = min(minimum, maximum)
        self.current = maximum
        self._cooldown = cooldown
        self._grow_after = grow_after
        self._on_change = on_change
        self._in_use = 0
        self._last_slow_down = float("-inf")
        self._last_change = time.monotonic()
        self._condition = asyncio.Condition()

    async def __aenter__(self) -> None:
        async with self._condition:
            self._grow_if_calm()
            await self._condition.wait_for(lambda: self._in_use < self.current)
            self._in_use += 1

    async def __aexit__(self, *exc_info: object) -> None:
        async with self._condition:
            self._in_use -= 1
            self._grow_if_calm()
            self._condition.notify_all()

    async def set_maximum(self, maximum: int) -> None:
        async with self._condition:
            self.maximum = self.current = maximum
            self.minimum = min(self._floor, maximum)
            self._last_change = time.monotonic()
            self._condition.notify_all()

    def slow_down(self) -> None:
        now = time.monotonic()
        if now - self._last_slow_down < self._cooldown:
            return
        self._last_slow_down = self._last_change = now
        self._set(max(self.minimum, min(self.current - 1, self.current * 3 // 4)))

    def _grow_if_calm(self) -> None:
        now = time.monotonic()
        if self.current < self.maximum and now - self._last_change >= self._grow_after:
            self._last_change = now
            self._set(self.current + 1)

    def _set(self, new: int) -> None:
        old, self.current = self.current, new
        if new != old and self._on_change:
            self._on_change(old, new)
