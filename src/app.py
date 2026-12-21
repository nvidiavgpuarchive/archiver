"""
A sync run: archive everything one source offers.

The main loop keeps the workers fed with one driver at a time from the
source while the verifier confirms finished uploads, until every driver is
verified or the user presses Ctrl+C. Saving config/config.yaml meanwhile
applies the settings that can change while running (see app_config):

    source ──next_task──> queue ──> workers ──NOT_VERIFIED──> verifier ──> COMPLETE
                                       └── failure: INCOMPLETE, retried later
"""

import asyncio
import os
import signal
import traceback
from collections.abc import Callable
from datetime import datetime
from types import FrameType

import db
import paths
from app_config import AppConfig, LiveConfig
from db import VerificationState
from domain import SOURCE_AWS_S3, SOURCE_NVIDIA, QueueItem
from gmail_client import GmailClient
from ia_client import IAClient
from logger import get_logger
from sources.aws_s3 import AwsS3
from sources.base import Source
from sources.nvidia import NvidiaWebPortal
from tui import TerminalUI
from utils.files import proj_path, remove_dir
from utils.timing import Every
from verifier import Verifier
from worker import WorkerPool

_logger = get_logger(__name__)

# How often to check the source's login is still valid.
LOGIN_CHECK_INTERVAL = 300


def make_source(name: str, config: AppConfig) -> Source:
    if name == SOURCE_NVIDIA:
        gmail_client = GmailClient(
            config.imap.host,
            config.imap.port,
            config.imap.username,
            config.imap.password,
        )
        return NvidiaWebPortal(
            username=config.nvidia_portal.nvidia_username,
            password=config.nvidia_portal.nvidia_password,
            gmail_client=gmail_client,
            https_proxy=config.global_.https_proxy,
            browser_executable=config.nvidia_portal.browser_executable,
        )
    if name == SOURCE_AWS_S3:
        return AwsS3(config.aws_s3)
    raise ValueError(f"Unknown sync source: {name}")


async def run_sync(
    source: Source,
    live_config: LiveConfig,
    uploader: IAClient | None = None,
    verifier_client: IAClient | None = None,
    verify_every: int = 10,
) -> None:
    """
    Archive everything `source` offers. `uploader` and `verifier_client`
    default to real Internet Archive clients built from the config.
    """
    config = live_config.current
    download_dir = config.global_.download_dir
    if not os.path.exists(download_dir):
        os.mkdir(download_dir)
    elif os.listdir(download_dir):
        _logger.critical(f"Download dir '{download_dir}' not empty, exiting.")
        raise SystemExit(-1)

    if uploader is None:
        uploader = IAClient(
            config.ia.s3_access_key,
            config.ia.s3_secret_key,
            https_proxy=config.global_.https_proxy if config.ia.use_proxy else None,
            max_connections=config.ia.max_connections,
            connections_per_file=config.ia.connections_per_file,
            ignore_slowdowns=config.ia.ignore_slowdowns,
        )
    if verifier_client is None:
        verifier_client = IAClient("", "", https_proxy=config.global_.https_proxy)

    # Drivers this run neither queues nor waits for: the other source's (an
    # AWS sync doesn't wait on NVIDIA's drivers, nor the reverse) and, for
    # NVIDIA, the blacklist.
    other_sources = frozenset(
        await asyncio.to_thread(db.download_ids_not_from, source.name)
    )

    def skipped() -> frozenset[str]:
        if source.name != SOURCE_NVIDIA:
            return other_sources
        return other_sources | live_config.current.nvidia_blacklist.download_ids

    ui = TerminalUI(skipped=skipped)
    shutdown = asyncio.Event()
    previous_sigint_handler = signal.signal(
        signal.SIGINT, ShutdownSignalHandler(shutdown, ui)
    )
    signal.siginterrupt(signal.SIGINT, False)

    db.mark_all_pending_incomplete()
    await ui.start()

    queue: asyncio.Queue[QueueItem] = asyncio.Queue()
    workers = WorkerPool(queue, live_config, uploader)
    await workers.resize(config.global_.num_workers)
    ui.show_workers(workers.workers)
    verifier = await Verifier(verifier_client, delay=verify_every).start()

    async def apply_config(new: AppConfig) -> None:
        await uploader.set_limits(
            new.ia.max_connections,
            new.ia.connections_per_file,
            new.ia.ignore_slowdowns,
        )
        await workers.resize(new.global_.num_workers)

    live_config.on_change(apply_config)
    config_watch = asyncio.create_task(live_config.watch(shutdown))

    try:
        await _log_in_and_sync(source)
        await _feed_workers(source, queue, workers, shutdown, skipped)
    except Exception as e:
        _logger.critical(f"Unexpected exception '{e}', quitting.")
        traceback.print_exc()
    finally:
        ui.set_status("Stopping", "dark_orange3")
        shutdown.set()
        await workers.stop()
        await config_watch
        await verifier.stop()
        await ui.stop()
        await source.close()

        remove_dir(download_dir)
        os.mkdir(download_dir)
        signal.signal(signal.SIGINT, previous_sigint_handler)
        _logger.info("Program stopped.")


async def _log_in_and_sync(source: Source) -> None:
    """Log in if needed, then add any drivers the source lists that the database lacks."""
    if not await source.is_logged_in():
        await source.login()
    meta_list = await source.list_meta()
    await asyncio.to_thread(db.sync_meta_to_db, meta_list, source.name)


async def _feed_workers(
    source: Source,
    queue: asyncio.Queue[QueueItem],
    workers: WorkerPool,
    shutdown: asyncio.Event,
    skipped: Callable[[], frozenset[str]],
) -> None:
    """
    Whenever a worker is free, queue the next driver; return once all of
    this source's drivers are verified, leaving out the `skipped` ones.
    """
    status_log = Every(30)
    login_check = Every(LOGIN_CHECK_INTERVAL)
    login_check.due()  # _log_in_and_sync() has just run

    while not shutdown.is_set():
        await asyncio.sleep(1)

        if login_check.due() and not await source.is_logged_in():
            await _log_in_and_sync(source)

        if not workers.any_idle():
            if status_log.due():
                _logger.debug("No idle workers, standby.")
            continue

        skip = skipped()
        states = await asyncio.to_thread(db.get_states_count, skip)
        total = await asyncio.to_thread(db.get_meta_count, skip)
        if states[VerificationState.COMPLETE] >= total:
            _logger.info("All tasks verified, quitting.")
            return
        in_progress_or_done = (
            states[VerificationState.COMPLETE]
            + states[VerificationState.PENDING]
            + states[VerificationState.NOT_VERIFIED]
        )
        if in_progress_or_done >= total:
            if status_log.due():
                _logger.debug("No new tasks to queue, standby.")
            continue

        try:
            meta = await asyncio.to_thread(db.next_task, source.name, skip)
            if not meta:
                if status_log.due():
                    _logger.debug(f"No {source.name} tasks to queue, standby.")
                continue
            download = await source.get_download_url(meta["downloadId"])
        except Exception as e:
            _logger.exception(
                f"Failed to get download url with exception '{e}', retrying."
            )
            login_check.make_due()  # an expired login is the usual cause
            continue
        if not download:
            _logger.warning(
                f"Failed to resolve download url for {source.name} "
                f"downloadId '{meta['downloadId']}', skipping."
            )
            continue

        await queue.put({"meta": meta, "download": download})
        _logger.info(f"Task '{meta['description']}' queued.")


class ShutdownSignalHandler:
    """
    Ctrl+C once: finish the current work and stop. Twice: quit now, writing
    the stack to a crash log in data/. Three times: quit without
    the log.
    """

    def __init__(self, shutdown: asyncio.Event, ui: TerminalUI) -> None:
        self._shutdown = shutdown
        self._ui = ui
        self._presses = 0
        self._logger = get_logger("signal handler")

    def __call__(self, signum: int, frame: FrameType | None) -> None:
        self._presses += 1
        if self._presses == 1:
            self._logger.warning(
                "Terminating command received, wait for current loop to complete."
            )
            self._logger.warning("Note: IA upload task will not be interrupted.")
            self._ui.set_status("Sig Recved", "red3")
            self._shutdown.set()
        elif self._presses == 2:
            self._logger.warning("Force terminating...")
            self._write_crash_log(frame)
            self._logger.warning("Force quitting...")
            os._exit(1)
        else:
            os._exit(2)

    def _write_crash_log(self, frame: FrameType | None) -> None:
        try:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            crash_file = proj_path(f"{paths.DATA_DIR}/crash_{timestamp}.log")
            with open(crash_file, "w") as f:
                f.write(f"Emergency shutdown triggered at {datetime.now()}\n")
                f.write("\nTraceback at point of interrupt:\n\n\n")
                traceback.print_stack(frame, file=f)
            self._logger.warning(f"Crash log saved to '{crash_file}'")
        except OSError as e:
            self._logger.exception(f"Could not write the crash log: {e}")
            self._logger.warning("Quit without saving the log.")
