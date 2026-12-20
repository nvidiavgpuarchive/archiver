"""Small text and data formatting helpers."""

import html
from typing import Any

_LONG_UNITS = ["bytes", "kilobytes", "megabytes", "gigabytes", "terabytes", "petabytes"]
_SHORT_UNITS = ["B", "KB", "MB", "GB", "TB", "PB"]


def format_size(num_bytes: int, long: bool = True) -> str:
    """Human-readable size using powers of 1024, e.g. '1.5 gigabytes' or '1.5 GB'."""
    units = _LONG_UNITS if long else _SHORT_UNITS
    for power in range(len(units) - 1, -1, -1):
        if num_bytes >= 1024**power:
            return f"{round(num_bytes / 1024**power, 2)} {units[power]}"
    return f"{num_bytes} {units[0]}"


def html_code_block(text: str) -> str:
    return f"<pre><code>{html.escape(text)}</code></pre>"


def drop_empty_values(data: Any) -> Any:
    """
    Recursively remove dict entries whose value is falsy (None, "", 0, False,
    or an empty/all-empty dict or list), and empty strings from lists.
    """
    if isinstance(data, dict):
        return {
            k: drop_empty_values(v)
            for k, v in data.items()
            if v and (not isinstance(v, (dict, list)) or drop_empty_values(v))
        }
    if isinstance(data, list):
        return [drop_empty_values(item) for item in data if item != ""]
    return data


def is_number(s: str) -> bool:
    try:
        float(s.strip())
        return True
    except ValueError:
        return False
