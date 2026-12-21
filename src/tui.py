"""
The live status display pinned to the bottom of the terminal during a sync:

    Running ━━━━━━━━━━━━━━━━━━━━  1909/1910  ? 0  ✔ 1909  ✗ 1
    ⬇ 12.3 megabytes/s ⬆ 4.5 megabytes/s | Workers 6/8 Threads 9 Coroutines 42 Mem 210.3 MB

A background thread refreshes the numbers once a second, reading the
database directly; the speeds are computed from the downloader's and
uploader's byte counters whenever Rich redraws.
"""

import asyncio
import gc
import os
import threading
import time
import types
from collections.abc import Callable, Collection

import psutil
from rich.live import Live
from rich.progress import BarColumn, Progress, ProgressColumn, Task, TextColumn
from rich.table import Table
from rich.text import Text

import db
from db import VerificationState
from downloader import AsyncChunkDownloader
from ia_client import IAClient
from logger import get_logger
from utils.formatting import format_size
from worker import Worker


class TerminalUI:
    """
    The progress bar and status bar under the log. `skipped` gives the
    downloadIds (the blacklist) to leave out of the counts.
    """

    def __init__(self, skipped: Callable[[], Collection[str]] = lambda: ()) -> None:
        self._logger = get_logger("ui worker")
        self._skipped = skipped
        self._status_column = _TextColumn("Running", "green")
        self._stats = _Stats()
        self._workers: list[Worker] = []

        self._progress_bar = Progress(
            self._status_column,
            BarColumn(),
            TextColumn("{task.completed}/{task.total}"),
            _ValueColumn(lambda: self._stats.not_verified, "?", "bright_yellow"),
            _ValueColumn(lambda: self._stats.complete, "✔", "bright_green"),
            _ValueColumn(lambda: self._stats.incomplete, "✗", "bright_red"),
            refresh_per_second=10,
            transient=True,
        )
        self._status_bar = Progress(
            _SpeedColumn(
                lambda: AsyncChunkDownloader.total_bytes_downloaded, "⬇", "green"
            ),
            _SpeedColumn(lambda: IAClient.total_bytes_uploaded, "⬆", "blue"),
            TextColumn("[bold]|[/bold]"),
            _ValueColumn(self._active_workers, "Workers", "bright_white"),
            _ValueColumn(threading.active_count, "Threads", "yellow"),
            _ValueColumn(lambda: self._stats.coroutines, "Coroutines", "cyan"),
            _ValueColumn(
                lambda: format_size(self._stats.memory, long=False), "Mem", "magenta"
            ),
        )
        self._progress_task = self._progress_bar.add_task(
            "Processing", total=0, start=False
        )
        self._status_task = self._status_bar.add_task("Status", total=0, start=False)

        layout = Table.grid(padding=(0, 1))
        layout.add_row(Text(""))
        layout.add_row(self._progress_bar)
        layout.add_row(self._status_bar)
        self._live_display = Live(layout, refresh_per_second=10, transient=True)

        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._refresh_every_second, daemon=True)

    async def start(self) -> "TerminalUI":
        self._live_display.start()
        self._thread.start()
        self._logger.info("UI Worker started.")
        return self

    async def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            await asyncio.to_thread(self._thread.join)
        self._progress_bar.stop()
        self._status_bar.stop()
        self._live_display.stop()
        self._logger.info("UI Worker stopped.")

    def show_workers(self, workers: list[Worker]) -> None:
        """Count these workers in the status bar's "Workers active/total"."""
        self._workers = workers

    def _active_workers(self) -> str:
        active = sum(1 for worker in self._workers if worker.is_active())
        return f"{active}/{len(self._workers)}"

    def set_status(self, text: str, color: str) -> None:
        """Change the word at the left of the progress bar ("Running", "Stopping", ...)."""
        self._status_column.update(text, color)

    def _refresh_every_second(self) -> None:
        started = False
        while not self._stop.wait(1):
            skip = self._skipped()
            states = db.get_states_count(skip)
            total = db.get_meta_count(skip)
            self._stats = _Stats(
                complete=states[VerificationState.COMPLETE],
                incomplete=states[VerificationState.INCOMPLETE],
                not_verified=states[VerificationState.NOT_VERIFIED],
                coroutines=_count_coroutines(),
                memory=psutil.Process(os.getpid()).memory_info().rss,
            )
            if not started:
                self._progress_bar.start_task(self._progress_task)
                self._status_bar.start_task(self._status_task)
                started = True
            self._progress_bar.update(
                self._progress_task, total=total, completed=self._stats.complete
            )


class _Stats:
    """A snapshot of the numbers shown; replaced as a whole so the display never sees a half-update."""

    def __init__(
        self,
        complete: int = 0,
        incomplete: int = 0,
        not_verified: int = 0,
        coroutines: int = 0,
        memory: int = 0,
    ) -> None:
        self.complete = complete
        self.incomplete = incomplete
        self.not_verified = not_verified
        self.coroutines = coroutines
        self.memory = memory


def _count_coroutines() -> int:
    """Coroutine objects alive in the process (a scan of all objects, so call it rarely)."""
    return sum(1 for obj in gc.get_objects() if isinstance(obj, types.CoroutineType))


class _ValueColumn(ProgressColumn):
    """Shows `label value`, reading the value when the display redraws."""

    def __init__(self, get_value: Callable[[], object], label: str, color: str) -> None:
        super().__init__()
        self._get_value = get_value
        self._label = label
        self._color = color

    def render(self, task: Task) -> Text:
        return Text(f"{self._label} {self._get_value()}", style=self._color)


class _TextColumn(ProgressColumn):
    def __init__(self, text: str, color: str) -> None:
        super().__init__()
        self._text = text
        self._color = color

    def render(self, task: Task) -> Text:
        return Text(self._text, style=self._color)

    def update(self, text: str, color: str) -> None:
        self._text = text
        self._color = color


class _SpeedColumn(ProgressColumn):
    """Bytes per second of an ever-growing byte counter, averaged over at least half a second."""

    def __init__(
        self, get_total_bytes: Callable[[], int], icon: str, color: str
    ) -> None:
        super().__init__()
        self._get_total_bytes = get_total_bytes
        self._icon = icon
        self._color = color
        self._last_time: float | None = None
        self._last_bytes = 0
        self._speed = 0.0

    def render(self, task: Task) -> Text:
        now = time.time()
        total_bytes = self._get_total_bytes()
        if self._last_time is None:
            self._last_time, self._last_bytes = now, total_bytes
        elif now - self._last_time > 0.5:
            self._speed = (total_bytes - self._last_bytes) / (now - self._last_time)
            self._last_time, self._last_bytes = now, total_bytes
        return Text(
            f"{self._icon} {format_size(int(self._speed), long=True)}/s",
            style=self._color,
        )
