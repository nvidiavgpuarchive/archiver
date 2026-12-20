"""File checksums."""

import threading
from collections.abc import Callable
from typing import Any


def hash_file(path: str, algorithms: list[Callable[[], Any]]) -> dict[str, str]:
    """
    Return {algorithm name: hex digest} for the file at `path`.

    The whole file is read into memory once and each algorithm runs in its own
    thread (hashlib releases the GIL), which is much faster than streaming but
    needs as much free RAM as the file is large. Call it via asyncio.to_thread.
    """
    with open(path, "rb") as f:
        data = f.read()

    digests: dict[str, str] = {}

    def compute(algorithm: Callable[[], Any]) -> None:
        h = algorithm()
        h.update(data)
        digests[h.name] = h.hexdigest()

    threads = [
        threading.Thread(target=compute, args=(algorithm,)) for algorithm in algorithms
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return digests
