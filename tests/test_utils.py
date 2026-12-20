import asyncio

import pytest

from utils.aio import gather_or_cancel
from utils.files import byte_ranges
from utils.formatting import drop_empty_values, format_size
from utils.timing import Every


@pytest.mark.asyncio
async def test_gather_or_cancel_stops_the_others_on_failure() -> None:
    slow_was_cancelled = asyncio.Event()

    async def slow() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            slow_was_cancelled.set()
            raise

    async def failing() -> None:
        await asyncio.sleep(0.01)
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await gather_or_cancel(slow(), failing())
    assert slow_was_cancelled.is_set()


@pytest.mark.asyncio
async def test_gather_or_cancel_returns_results_in_order() -> None:
    async def value(v: int) -> int:
        await asyncio.sleep(0.01 * (3 - v))
        return v

    assert await gather_or_cancel(value(1), value(2)) == [1, 2]


def test_byte_ranges_cover_everything() -> None:
    assert byte_ranges(10, 3) == [(0, 4), (4, 7), (7, 10)]
    assert byte_ranges(2, 4) == [(0, 1), (1, 2), (2, 2), (2, 2)]


def test_format_size() -> None:
    assert format_size(0) == "0 bytes"
    assert format_size(1536, long=False) == "1.5 KB"
    assert format_size(3 * 1024**3) == "3.0 gigabytes"


def test_drop_empty_values() -> None:
    data = {"a": "", "b": None, "c": {"d": ""}, "e": ["x", ""], "f": 0, "g": "keep"}
    assert drop_empty_values(data) == {"e": ["x"], "g": "keep"}


def test_every() -> None:
    every = Every(1000)
    assert every.due()
    assert not every.due()
    every.make_due()
    assert every.due()
