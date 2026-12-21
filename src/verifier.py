"""
The verifier confirms uploads. Every few seconds it takes a batch of
NOT_VERIFIED entries and asks the Internet Archive whether each item holds a
file with the recorded MD5: if so the entry becomes COMPLETE, if not
INCOMPLETE (the main loop will retry it). Items IA is still processing are
checked again in a later round.
"""

import asyncio

import db
from db import VerificationState
from ia_client import IAClient
from logger import get_logger
from utils.timing import Every
from worker import WorkerState


class Verifier:
    def __init__(
        self, ia_client: IAClient, delay: int = 10, batch_size: int = 8
    ) -> None:
        self._ia = ia_client
        self._delay = delay
        self._batch_size = batch_size
        self._logger = get_logger("verification")
        self._status_log = Every(30)

        self._state = WorkerState.IDLE
        self._task: asyncio.Task | None = None
        self._shutdown = asyncio.Event()

    def is_idle(self) -> bool:
        return self._state == WorkerState.IDLE

    async def start(self) -> "Verifier":
        self._task = asyncio.create_task(self._run())
        self._logger.info("Verification worker started.")
        return self

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._shutdown.set()
            await self._task

    async def _run(self) -> None:
        while not await self._shutdown_within(self._delay):
            try:
                await self._verify_batch()
            except Exception as e:
                # Keep going: a dead verifier would leave the main loop waiting forever.
                self._logger.exception(
                    f"Verification round failed, retrying next round: {e}"
                )
        self._logger.info("Verification worker stopped.")

    async def _shutdown_within(self, seconds: float) -> bool:
        try:
            await asyncio.wait_for(self._shutdown.wait(), timeout=seconds)
            return True
        except asyncio.TimeoutError:
            return False

    async def _verify_batch(self) -> None:
        states = await asyncio.to_thread(db.get_states_count)
        unverified_count = states[VerificationState.NOT_VERIFIED]
        if self._status_log.due():
            # Nothing to verify is the usual idle state: only worth a debug line.
            log = self._logger.info if unverified_count else self._logger.debug
            log(f"Verification worker running, {unverified_count} to verify.")
        if not unverified_count:
            self._state = WorkerState.IDLE
            return
        self._state = WorkerState.RUNNING

        for identifier in await asyncio.to_thread(db.mark_fileless_entries_incomplete):
            self._logger.warning(
                f"Archive '{identifier}' marked incomplete because no file associated. "
                f"This is NOT normal."
            )

        archives = await asyncio.to_thread(db.unverified_archives, self._batch_size)
        results = await asyncio.gather(
            *(
                self._ia.verify_bucket(a.identifier, {a.filename: a.md5}, timeout=5)
                for a in archives
            ),
            return_exceptions=True,
        )

        for archive, result in zip(archives, results, strict=True):
            if isinstance(result, BaseException):  # not ready yet, or IA unreachable
                continue
            missing_files, ia_meta = result
            ok = not missing_files
            await asyncio.to_thread(
                db.record_verification, archive.identifier, ok, ia_meta
            )
            self._logger.info(f"Bucket '{archive.identifier}' verified to be {ok}")
