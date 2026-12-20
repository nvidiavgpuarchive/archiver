"""File checksums."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

READ_SIZE = 64 * 1024**2


def hash_file(path: str, algorithms: list[Callable[[], Any]]) -> dict[str, str]:
    """
    Return {algorithm name: hex digest} for the file at `path`.

    The file is read once, 64 MB at a time, and each piece is fed to all the
    algorithms in parallel threads (hashlib releases the GIL), so memory use
    stays small even for files larger than RAM. Call it via asyncio.to_thread.
    """
    hashes = [algorithm() for algorithm in algorithms]
    with open(path, "rb") as f, ThreadPoolExecutor(len(hashes)) as pool:
        while piece := f.read(READ_SIZE):
            list(pool.map(lambda h: h.update(piece), hashes))
    return {h.name: h.hexdigest() for h in hashes}
