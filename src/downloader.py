"""
Downloads one file over HTTP, in parallel byte-range chunks when the server
supports it and the file is large enough, resuming each chunk after errors.

    path = await AsyncChunkDownloader(url, output_dir, cookies=cookies).download()

Each instance downloads one file once.
"""

import asyncio
import os
import pathlib
import re
import ssl
import urllib.parse
from collections.abc import Mapping

import aiofiles
import aiohttp

from errors import DownloadError
from logger import get_logger
from utils.aio import gather_or_cancel
from utils.files import byte_ranges, free_space, remove_files, sanitize_filename
from utils.formatting import format_size

_logger = get_logger(__name__)

# Files up to this size are downloaded in one piece even if ranges are supported.
CHUNKING_THRESHOLD = 128 * 1024**2
READ_SIZE = 64 * 1024


class AsyncChunkDownloader:
    total_bytes_downloaded = 0  # across all downloaders, for the speed display

    def __init__(
        self,
        url: str,
        output_dir: str,
        num_chunks: int = 32,
        proxy: str | None = None,  # http(s)://user:pass@host:port
        cookies: dict[str, str] | None = None,
    ) -> None:
        self._url = url
        self._output_dir = output_dir
        os.makedirs(output_dir, exist_ok=True)
        self._num_chunks = num_chunks
        self._proxy = proxy
        self._cookies = cookies

        self._started = False
        # Filled in by _fetch_file_metadata():
        self._total_bytes = 0
        self._supports_range = False
        self._filename = ""

    async def download(self) -> str:
        """Download the file and return its path. Raises DownloadError on failure."""
        if self._started:
            raise DownloadError("Downloader reuse forbidden.")
        self._started = True

        await self._fetch_file_metadata()
        final_path = os.path.join(self._output_dir, self._filename)

        # Chunks and the merged file exist side by side, so twice the size is needed.
        if free_space(self._output_dir) < self._total_bytes * 2:
            raise DownloadError(f"Not enough free space in {self._output_dir}.")

        if self._total_bytes == 0:
            _logger.warning(f"{self._filename} length is 0!")
            pathlib.Path(final_path).touch()
            return final_path

        if not self._supports_range or self._total_bytes <= CHUNKING_THRESHOLD:
            _logger.debug(
                f"File {self._filename} does not support multipart downloading or is too small."
            )
            _logger.info(
                f"Downloading '{self._filename}' with one chunk, "
                f"total size {format_size(self._total_bytes)} "
            )
            return await self._download_whole(final_path)

        _logger.info(
            f"Downloading '{self._filename}' with {self._num_chunks} chunks, "
            f"total size {format_size(self._total_bytes)} "
        )
        ranges = byte_ranges(self._total_bytes, self._num_chunks)
        chunk_paths = await gather_or_cancel(
            *(
                self._download_chunk(start, end, i)
                for i, (start, end) in enumerate(ranges)
            )
        )

        downloaded = sum(os.path.getsize(p) for p in chunk_paths)
        if downloaded != self._total_bytes:
            await asyncio.to_thread(remove_files, chunk_paths)
            raise DownloadError(
                f"Final size verification error. Expect {self._total_bytes} bytes, "
                f"got {downloaded} bytes"
            )

        await asyncio.to_thread(self._merge_chunks, chunk_paths, final_path)
        _logger.info(f"Done with {final_path}")
        return final_path

    async def _fetch_file_metadata(self, attempts: int = 3) -> None:
        """Find the file's size and name with a HEAD request, and whether ranges work."""
        last_error: Exception | None = None
        for _ in range(attempts):
            try:
                async with aiohttp.ClientSession(cookies=self._cookies) as session:
                    async with session.head(self._url, proxy=self._proxy) as resp:
                        if resp.status >= 400:
                            raise DownloadError(
                                f"Failed to fetch file metadata for {self._url}: {resp.status}"
                            )
                        content_length = resp.headers.get("content-length")
                        if content_length is None:
                            raise DownloadError(
                                f"Failed to fetch content length for {self._url}"
                            )
                        self._total_bytes = int(content_length)
                        self._filename = sanitize_filename(
                            self._filename_from_headers(resp.headers)
                        )
                        break
            except Exception as e:
                _logger.debug(f"Fetching metadata failed with error {e}, retrying.")
                last_error = e
        else:
            raise DownloadError(
                f"Unable to fetch metadata for url {self._url}, last exception: {last_error}"
            )

        self._supports_range = await self._server_supports_range()

    def _filename_from_headers(self, headers: Mapping[str, str]) -> str:
        """The name from Content-Disposition, else the last part of the URL path."""
        content_disposition = headers.get("Content-Disposition", "")
        match = re.search(
            r'filename\*?=(?:UTF-8\'\')?["\']?([^"\';]+)', content_disposition
        )
        if match:
            return match.group(1)
        return os.path.basename(urllib.parse.urlparse(self._url).path)

    async def _server_supports_range(self, attempts: int = 3) -> bool:
        """Whether a HEAD request advertises `Accept-Ranges: bytes`."""
        last_error: Exception | None = None
        for _ in range(attempts):
            try:
                async with aiohttp.ClientSession(cookies=self._cookies) as session:
                    async with session.head(self._url, proxy=self._proxy) as resp:
                        return resp.headers.get("Accept-Ranges", "") == "bytes"
            except Exception as e:
                _logger.debug(f"Head request error with {e}, retrying.")
                last_error = e
        _logger.warning(
            f"Checking range support failed after {attempts} attempts, assuming none. "
            f"Last exception: {last_error}"
        )
        return False

    async def _download_whole(self, path: str, attempts: int = 3) -> str:
        """Download the file in one request, starting over on errors."""
        for _ in range(attempts):
            try:
                received = 0
                async with aiohttp.ClientSession(cookies=self._cookies) as session:
                    async with session.get(self._url, proxy=self._proxy) as resp:
                        resp.raise_for_status()
                        async with aiofiles.open(path, "wb") as f:
                            async for piece in resp.content.iter_chunked(READ_SIZE):
                                await f.write(piece)
                                received += len(piece)
                                AsyncChunkDownloader.total_bytes_downloaded += len(
                                    piece
                                )
                if received != self._total_bytes:
                    raise DownloadError(
                        f"Basic download size verification error, "
                        f"expect {self._total_bytes}, got {received}."
                    )
                return path
            except Exception as e:
                _logger.warning(f"Download error: {e}, try again.")

        remove_files([path])
        raise DownloadError(f"Failed to download {path}")

    async def _download_chunk(
        self, start: int, end: int, index: int, attempts: int = 5
    ) -> str:
        """
        Download bytes [start, end) to their own chunk file and return its path.

        After an error the download resumes from the last byte received. It
        gives up after `attempts` consecutive tries that receive nothing,
        waiting 1, 2, 4, ... seconds between them.
        """
        chunk_path = os.path.join(self._output_dir, f"{self._filename}.{index}.chunk")
        received = 0
        received_at_last_try = 0
        last_error: Exception | None = None

        failures_without_progress = 0
        while failures_without_progress < attempts:
            # HTTP ranges are inclusive at both ends.
            headers = {"Range": f"bytes={start + received}-{end - 1}"}
            connector = aiohttp.TCPConnector(force_close=True)
            try:
                async with aiohttp.ClientSession(
                    connector=connector, cookies=self._cookies
                ) as session:
                    async with session.get(
                        self._url, headers=headers, proxy=self._proxy
                    ) as resp:
                        if resp.status not in (200, 206):
                            raise DownloadError(
                                f"Chunk download failed with status {resp.status}, "
                                f"headers: {headers}"
                            )
                        async with aiofiles.open(chunk_path, "ab") as f:
                            async for piece in resp.content.iter_chunked(READ_SIZE):
                                await f.write(piece)
                                received += len(piece)
                                AsyncChunkDownloader.total_bytes_downloaded += len(
                                    piece
                                )
                break  # finished
            except (
                aiohttp.ClientConnectionError,
                ConnectionResetError,
                ssl.SSLError,
            ) as e:
                _logger.debug(f"Chunk {index} connection error: {e}, retrying...")
                last_error = e
            except Exception as e:
                _logger.debug(f"Chunk {index} download error: {e}, retrying...")
                last_error = e

            if received == received_at_last_try:
                await asyncio.sleep(2**failures_without_progress)
                failures_without_progress += 1
            else:
                failures_without_progress = 0
                received_at_last_try = received
        else:
            remove_files([chunk_path])
            raise DownloadError(
                f"After {attempts} attempts failed to download part {index} from "
                f"{self._url}, last exception: {last_error}"
            )

        if received != end - start:
            raise DownloadError(
                f"Chunk download failed, expect {end - start} bytes, got {received} bytes"
            )
        _logger.debug(
            f"Chunk {index} downloaded to {chunk_path}, size {format_size(received)}"
        )
        return chunk_path

    def _merge_chunks(self, chunk_paths: list[str], final_path: str) -> None:
        """Concatenate the chunk files into `final_path`, deleting each chunk after use."""
        if len(chunk_paths) == 1:
            os.rename(chunk_paths[0], final_path)
            return

        _logger.debug(f"Start to merge {self._filename} into {final_path}")
        with open(final_path, "wb") as out:
            for chunk_path in chunk_paths:
                with open(chunk_path, "rb") as chunk:
                    while piece := chunk.read(READ_SIZE):
                        out.write(piece)
                os.remove(chunk_path)
