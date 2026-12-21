"""
Workers take drivers off the queue and archive them one at a time:

    download -> check the zip's CRC -> hash -> upload to the Internet Archive
    -> record the checksums in the database

The archive entry then waits as NOT_VERIFIED until the verifier confirms the
upload. If any step fails the entry is marked INCOMPLETE and the main loop
queues it again later.
"""

import asyncio
import hashlib
import os
import random
import re
import string
import tempfile
from enum import Enum

import db
from app_config import LiveConfig
from domain import QueueItem
from downloader import AsyncChunkDownloader
from errors import ArchiverError, DownloadError
from ia_client import IAClient
from logger import get_logger
from utils.aio import is_link_alive, run_until_shutdown
from utils.files import remove_dir, zip_crc_ok, zip_list_files
from utils.formatting import html_code_block
from utils.hashing import hash_file

HASH_ALGORITHMS = [
    hashlib.md5,
    hashlib.sha1,
    hashlib.sha256,
    hashlib.sha512,
    hashlib.blake2b,
]

# Files bigger than this are uploaded to the Internet Archive in parts.
MULTIPART_UPLOAD_THRESHOLD = 256 * 1024**2


class WorkerState(Enum):
    IDLE = "idle"
    RUNNING = "running"
    DEAD = "dead"


class Worker:
    def __init__(
        self,
        worker_id: int,
        queue: asyncio.Queue,
        config: LiveConfig,
        ia_client: IAClient,
    ) -> None:
        self._worker_id = worker_id
        self._queue = queue
        self._config = config
        self._ia = ia_client
        self._logger = get_logger(f"worker {worker_id}")

        self._state = WorkerState.IDLE
        self._task: asyncio.Task | None = None
        self._shutdown = asyncio.Event()
        self._retiring = False

    def is_idle(self) -> bool:
        return self._state == WorkerState.IDLE

    def is_active(self) -> bool:
        """Working on a driver (downloading, checking or uploading it)."""
        return self._state == WorkerState.RUNNING

    async def start(self) -> "Worker":
        self._task = asyncio.create_task(self._run())
        return self

    def retire(self) -> None:
        """Stop after the current item (if any), without interrupting it."""
        self._retiring = True

    async def stop(self) -> None:
        """Finish the current item (downloads are interrupted, uploads are not) and stop."""
        if self._task and not self._task.done():
            self._shutdown.set()
            await self._task

    async def _run(self) -> None:
        self._logger.info(f"Worker {self._worker_id} started.")
        try:
            while not self._shutdown.is_set() and not self._retiring:
                try:
                    item = await asyncio.wait_for(self._queue.get(), timeout=1)
                except asyncio.TimeoutError:
                    self._state = WorkerState.IDLE
                    continue

                self._state = WorkerState.RUNNING
                self._logger.info(f"Got task: '{item['meta']['description']}'")
                await self._process(item)
        except Exception as e:
            self._logger.exception(f"Worker {self._worker_id} crashed: {e}")
        finally:
            self._state = WorkerState.DEAD
            self._logger.info("Stopped.")

    async def _process(self, item: QueueItem) -> None:
        """Archive one item, marking its entry INCOMPLETE if anything fails."""
        try:
            identifier = await self._reserve_archive_entry(item)
        except Exception as e:
            self._logger.exception(f"Failed to create pending archive entry: {e}")
            return

        working_dir = tempfile.mkdtemp(dir=self._config.current.global_.download_dir)
        try:
            await self._archive(item, identifier, working_dir)
        except Exception as e:
            self._logger.warning(f"Task processing failed: {e}")
            await asyncio.to_thread(db.mark_incomplete, identifier)
            self._logger.info(f"ArchiveEntry '{identifier}' marked as incomplete.")
        finally:
            await asyncio.to_thread(remove_dir, working_dir)

    async def _archive(
        self, item: QueueItem, identifier: str, working_dir: str
    ) -> None:
        paths = await self._download(item, working_dir)
        if self._shutdown.is_set():
            raise ArchiverError("Shutdown received.")

        main_path = paths[0]
        await self._check_zip(main_path)
        checksums = await self._hash_files(paths)
        await self._upload(item, paths, identifier, checksums)

        main_checksums = checksums[os.path.basename(main_path)]
        await asyncio.to_thread(db.mark_uploaded, identifier, main_path, main_checksums)
        self._logger.info(f"ArchiveEntry '{identifier}' updated in db.")

    # Steps
    ##

    async def _reserve_archive_entry(self, item: QueueItem) -> str:
        """Mark the item's entry PENDING, giving it a new unique identifier if it has none."""
        filename = _filename_from_url(item["download"]["url"])
        if not filename:
            raise ArchiverError(
                f"Can't extract filename from url {item['download']['url']}"
            )
        suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
        new_identifier = f"{self._config.current.ia.bucket_prefix}{filename}_{suffix}"

        identifier = await asyncio.to_thread(
            db.reserve_archive_entry, item["meta"]["downloadId"], new_identifier
        )
        self._logger.info(f"Mark archive entry pending: '{identifier}'")
        return identifier

    async def _download(self, item: QueueItem, working_dir: str) -> list[str]:
        """Download the file, and its checksum file if there is one; the main file comes first."""
        download = item["download"]
        proxy = self._config.current.global_.https_proxy
        cookies = download.get("cookies")

        if not await is_link_alive(download["url"], proxy=proxy, cookies=cookies):
            raise DownloadError(
                f"Download link for downloadId '{item['meta']['downloadId']}' doesn't "
                f"work (expired, or the file is gone): {download['url']}"
            )

        main_path = await run_until_shutdown(
            AsyncChunkDownloader(
                download["url"],
                working_dir,
                num_chunks=self._config.current.downloader.num_chunks,
                proxy=proxy,
                cookies=cookies,
            ).download(),
            self._shutdown,
        )
        if not main_path:
            raise DownloadError("Download interrupted by shutdown.")
        paths = [main_path]

        if download["checksumUrl"]:
            checksum_path = await self._download_checksum_file(
                download["checksumUrl"], working_dir, proxy, cookies
            )
            if checksum_path:
                paths.append(checksum_path)
        return paths

    async def _download_checksum_file(
        self,
        url: str,
        working_dir: str,
        proxy: str,
        cookies: dict[str, str] | None,
        attempts: int = 3,
    ) -> str | None:
        """The checksum file is nice to have: on failure, log it and carry on without."""
        for attempt in range(1, attempts + 1):
            try:
                path = await run_until_shutdown(
                    AsyncChunkDownloader(
                        url, working_dir, proxy=proxy, cookies=cookies
                    ).download(),
                    self._shutdown,
                )
                if path:
                    return path
            except DownloadError as e:
                self._logger.debug(
                    f"Checksum download attempt {attempt} failed for {url}: {e}"
                )
        self._logger.warning(
            f"Checksum file {url} failed after {attempts} attempts. Skipping."
        )
        return None

    async def _check_zip(self, path: str) -> None:
        """Raise if a zip file is corrupt; other files can't be checked before upload."""
        self._logger.info(f"Generate checksum for {path}")
        if not path.endswith(".zip"):
            return
        if not await zip_crc_ok(path):
            raise DownloadError(f"CRC checksum failed, {path} corrupted.")
        self._logger.info(f"CRC checksum passed. '{os.path.basename(path)}' is good.")

    async def _hash_files(self, paths: list[str]) -> dict[str, dict[str, str]]:
        """{filename: {algorithm: hex digest}} for each file."""
        digests = await asyncio.gather(
            *(asyncio.to_thread(hash_file, path, HASH_ALGORITHMS) for path in paths)
        )
        return {
            os.path.basename(path): d for path, d in zip(paths, digests, strict=True)
        }

    async def _upload(
        self,
        item: QueueItem,
        paths: list[str],
        identifier: str,
        checksums: dict[str, dict[str, str]],
    ) -> None:
        """
        Upload the files to the item `identifier`, unless it already holds them.

        Upload errors are logged, not raised: the item often arrives intact
        anyway (e.g. when only deleting the placeholder failed), and the
        verifier checks what actually arrived and sends the entry back for a
        retry if something is missing.
        """
        self._logger.info(f"Start uploading '{identifier}' to IA.")
        main_path = paths[0]
        main_filename = os.path.basename(main_path)

        description = self._config.current.ia.common_description
        if main_filename.endswith(".zip"):
            files_in_zip = await asyncio.to_thread(zip_list_files, main_path)
            description += (
                "<br><p><strong>Files</strong></p>"
                + html_code_block("\n".join(files_in_zip))
                + "<br><hr>"
            )
        metadata = item["meta"] | {
            f"checksum-{algorithm}": digest
            for algorithm, digest in checksums[main_filename].items()
        }
        metadata["description"] = description

        try:
            missing, _ = await self._ia.verify_bucket(
                identifier, {name: c["md5"] for name, c in checksums.items()}, timeout=1
            )
            if not missing:
                self._logger.info(
                    f"Bucket '{identifier}' already exists on IA, skipping upload"
                )
                return

            await self._ia.create_bucket(
                bucket=identifier,
                filepaths=paths,
                meta_mediatype="software",
                meta_title=item["meta"]["description"],
                meta_description=description,
                meta_collection=self._config.current.ia.collection,
                custom_metadata=metadata,
                multipart=os.path.getsize(main_path) > MULTIPART_UPLOAD_THRESHOLD,
            )
        except Exception as e:
            self._logger.warning(
                f"Upload to IA possibly unsuccessful: {e}, leaving it to the verifier."
            )
            return
        self._logger.info(f"Upload '{identifier}' to IA finished.")


def _filename_from_url(url: str) -> str | None:
    """The last path segment of the URL, without any query string."""
    match = re.search(r"/([^/?#]+?)(?:\?.*)?$", url)
    return match.group(1) if match else None


class WorkerPool:
    """
    The running workers. resize() starts more, or retires some: they finish
    the driver they're on, then stop. `workers` is always the same list
    object (the status bar holds on to it) and leaves retiring workers out.
    """

    def __init__(
        self, queue: asyncio.Queue, config: LiveConfig, ia_client: IAClient
    ) -> None:
        self._queue = queue
        self._config = config
        self._ia = ia_client
        self.workers: list[Worker] = []
        self._retiring: list[Worker] = []
        self._next_id = 0
        self._logger = get_logger("workers")

    async def resize(self, size: int) -> None:
        if size == len(self.workers):
            return
        old_size = len(self.workers)
        while len(self.workers) < size:
            worker = Worker(self._next_id, self._queue, self._config, self._ia)
            self.workers.append(await worker.start())
            self._next_id += 1

        idle_first = sorted(self.workers, key=lambda worker: not worker.is_idle())
        for worker in idle_first[: len(self.workers) - size]:
            self.workers.remove(worker)
            worker.retire()
            self._retiring.append(worker)
        if old_size:
            self._logger.info(f"Workers {old_size} -> {size}.")

    def any_idle(self) -> bool:
        return any(worker.is_idle() for worker in self.workers)

    async def stop(self) -> None:
        await asyncio.gather(
            *(worker.stop() for worker in self.workers + self._retiring)
        )
