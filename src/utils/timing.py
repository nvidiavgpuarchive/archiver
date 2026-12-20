"""Rate limiting for repeated actions such as status log lines."""

import time


class Every:
    """
    Answers "is it time yet?" for something that should happen at most once
    per `seconds`. The first call to due() is always True.

        status_log = Every(30)
        if status_log.due():
            logger.info("still waiting")
    """

    def __init__(self, seconds: float) -> None:
        self._seconds = seconds
        self._last = 0.0

    def due(self) -> bool:
        now = time.time()
        if now - self._last >= self._seconds:
            self._last = now
            return True
        return False

    def make_due(self) -> None:
        """Make the next due() return True regardless of the interval."""
        self._last = 0.0
