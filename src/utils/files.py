"""Filesystem helpers: project paths, safe filenames, cleanup, and zip checks."""

import asyncio
import logging
import os
import re
import shutil
import zipfile
import zlib
from pathlib import Path
from typing import TextIO

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
# Not logger.get_logger(): logger imports this module.
_logger = logging.getLogger("archiver.files")


def proj_path(relative_path: str) -> str:
    """Return `relative_path` resolved against the project root (the folder above src/)."""
    return str(_PROJECT_ROOT / relative_path)


def sanitize_filename(
    filename: str, replacement: str = "_", max_length: int = 255
) -> str:
    """Replace characters that aren't allowed in filenames, keeping the extension when trimming."""
    sanitized = re.sub(r'[\\/*?:"<>|\r\n\t]', replacement, filename)
    sanitized = sanitized.replace(" ", "_").strip(".")

    if len(sanitized) > max_length:
        base, dot, ext = sanitized.partition(".")
        ext = (dot + ext) if dot else ""
        sanitized = base[: max_length - len(ext)] + ext

    return sanitized or "file"


def open_for_writing(path: str) -> TextIO:
    """Open `path` for writing as UTF-8 text, creating its parent folders first."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return open(path, "w", encoding="utf-8")


def remove_files(paths: list[str]) -> None:
    """Delete each file in `paths`, skipping any that are already gone."""
    for path in paths:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def remove_dir(path: str) -> None:
    """Delete a folder and everything in it; do nothing if it doesn't exist."""
    shutil.rmtree(path, ignore_errors=True)


def free_space(path: str) -> int:
    """Bytes available to this user on the filesystem holding `path`."""
    stat = os.statvfs(path)
    return stat.f_bavail * stat.f_frsize


def byte_ranges(total_size: int, parts: int) -> list[tuple[int, int]]:
    """
    Split `total_size` bytes into `parts` contiguous [start, end) ranges whose
    sizes differ by at most one byte.
    """
    base, remainder = divmod(total_size, parts)
    ranges = []
    start = 0
    for i in range(parts):
        end = start + base + (1 if i < remainder else 0)
        ranges.append((start, end))
        start = end
    return ranges


def zip_list_files(zip_path: str) -> list[str]:
    with zipfile.ZipFile(zip_path) as z:
        return z.namelist()


async def zip_crc_ok(zip_path: str) -> bool:
    """
    Test the archive's CRCs: with 7-Zip (`7z t`, fast) when it's installed,
    otherwise with Python's zipfile (slower, and some compression methods it
    can't read are passed with a warning rather than failed).
    """
    if shutil.which("7z") is None:
        return await asyncio.to_thread(_zip_crc_ok_python, zip_path)
    try:
        process = await asyncio.create_subprocess_exec(
            "7z",
            "t",
            zip_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await process.communicate()
    except OSError:
        return False
    return "Everything is Ok" in stdout.decode(errors="replace")


def _zip_crc_ok_python(zip_path: str) -> bool:
    try:
        with zipfile.ZipFile(zip_path) as z:
            return z.testzip() is None  # testzip returns the first bad member
    except NotImplementedError as e:  # e.g. Deflate64, which only 7-Zip reads
        _logger.warning(f"Can't check '{zip_path}' without 7z ({e}); accepting it.")
        return True
    except (zipfile.BadZipFile, zlib.error, OSError, EOFError):  # corrupt
        return False
