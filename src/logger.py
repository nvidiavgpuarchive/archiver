"""
Logging for the whole program.

Modules call get_logger("name") at import time; nothing is printed or written
until main() calls setup_logging(), which sends INFO and above (DEBUG when the
DEBUG environment variable is set) to the terminal through Rich, and a plain
copy to data/lastlog.txt.
"""

import logging
import os

from rich.logging import RichHandler

import paths
from utils.files import proj_path

_ROOT_NAME = "archiver"


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"{_ROOT_NAME}.{name}")


def setup_logging() -> None:
    root = logging.getLogger(_ROOT_NAME)
    if root.handlers:  # already set up
        return

    level = logging.DEBUG if os.getenv("DEBUG") else logging.INFO
    root.setLevel(level)
    root.propagate = False

    console = RichHandler(
        show_time=True,
        show_level=True,
        show_path=False,
        rich_tracebacks=True,
        log_time_format="[%X]",
    )
    console.setLevel(level)
    console.addFilter(_add_short_name)
    console.setFormatter(_CenteredNameFormatter("[%(centered_name)s]  %(message)s"))
    root.addHandler(console)

    paths.make_data_dir()
    log_file = logging.FileHandler(proj_path(paths.LOG))
    log_file.setLevel(logging.INFO)
    log_file.addFilter(_add_short_name)
    log_file.setFormatter(
        logging.Formatter("[%(asctime)s][%(levelname)s][%(short_name)s] %(message)s")
    )
    root.addHandler(log_file)


def _add_short_name(record: logging.LogRecord) -> bool:
    """Give records a `short_name` without the 'archiver.' prefix, for display."""
    record.short_name = record.name.removeprefix(f"{_ROOT_NAME}.")
    return True


class _CenteredNameFormatter(logging.Formatter):
    """
    Centres the logger name in a column as wide as the longest name seen so
    far, so that messages from different loggers line up.
    """

    def __init__(self, fmt: str) -> None:
        super().__init__(fmt)
        self._width = 14

    def format(self, record: logging.LogRecord) -> str:
        self._width = max(self._width, len(record.short_name))
        record.centered_name = record.short_name.center(self._width)
        return super().format(record)
