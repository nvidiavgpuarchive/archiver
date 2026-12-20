"""asyncio helpers shared by the downloader, uploader and workers."""

import asyncio
from collections.abc import Awaitable, Coroutine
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
