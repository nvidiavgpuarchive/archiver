"""
Async client for the Internet Archive's S3-like upload API (IAS3) and its
metadata API.

    https://github.com/vmbrasseur/IAS3API
    https://archive.org/developers/metadata-schema/index.html

In IAS3 terms an Internet Archive *item* is a *bucket*. An item is created by
uploading its first file with the item's metadata in x-archive-meta-* headers;
this client uploads a throwaway placeholder file for that, then the real
files, then deletes the placeholder. Large files can be uploaded in parts
(multipart), which IA takes longer to process afterwards.
"""

import asyncio
import math
import os
import random
import re
import tempfile
import urllib.parse
from collections.abc import AsyncIterator
from typing import Any
from xml.etree import ElementTree

import aiofiles
import aiohttp
from tenacity import retry, stop_after_attempt, wait_fixed

from errors import SlowDownError, UploadError
from logger import get_logger
from utils.aio import AdaptiveLimit, gather_or_cancel
from utils.files import byte_ranges, proj_path

_logger = get_logger("ia uploader")

S3_ENDPOINT = "https://s3.us.archive.org"
METADATA_ENDPOINT = "https://archive.org/metadata"

MEDIATYPES = ["texts", "etree", "audio", "movies", "software", "image", "data", "web"]

# Files smaller than this are uploaded in one request even when multipart is on.
MULTIPART_MIN_FILE_SIZE = 8 * 1024**2
# Size of each part of a multipart upload: small enough that a failed part
# costs little to resend, while a 20 GB file still needs only ~300 parts.
MULTIPART_PART_SIZE = 64 * 1024**2

# Uploads get a time limit that grows with their size (aiohttp's default
# limit is 5 minutes per request, which a slow large upload exceeds and then
# restarts from zero): a fixed margin plus the time to send at this speed.
UPLOAD_MIN_SPEED = 100 * 1024  # bytes per second; slower counts as stalled
UPLOAD_TIME_MARGIN = 120  # seconds
# Completing a multipart upload makes IA assemble the file, which can be slow.
MULTIPART_COMPLETE_TIMEOUT = 30 * 60  # seconds

# IA answers 503 SlowDown now and then when it's busy, and the retried
# request usually gets through. Only a part refused this many times in a row
# lowers the connection limit, which then grows back by one connection every
# CONNECTION_REGROW_AFTER seconds.
SLOWDOWN_STRIKES = 3
CONNECTION_REGROW_AFTER = 10  # seconds

# Metadata keys that create_bucket() takes as parameters.
_REQUIRED_METADATA_KEYS = [
    "identifier",
    "mediatype",
    "title",
    "description",
    "collection",
]


def build_item_headers(
    identifier: str,
    mediatype: str,
    title: str,
    description: str,
    collection: str,
    total_bytes: int,
    authorization: str,
    custom_metadata: dict[str, Any] | None = None,
    keep_old_version: bool = False,
    delete_derived_files: bool = True,
    skip_derive: bool = False,
) -> dict[str, str]:
    """
    The headers for the request that creates an item.

    custom_metadata adds x-archive-meta-<key> headers (keys may not contain
    "_"); list values become numbered headers (x-archive-meta01-<key>, ...).
    It may repeat a required key only with the same value.
    """
    if mediatype not in MEDIATYPES:
        raise ValueError(f"'{mediatype}' not in '{MEDIATYPES}'")
    if not (
        5 <= len(identifier) <= 100
        and re.fullmatch(r"[A-Za-z0-9._-]+", identifier)
        and (identifier[0].isalpha() or identifier.isnumeric())
    ):
        raise ValueError(f"Invalid identifier '{identifier}'")

    required = {
        "identifier": identifier,
        "mediatype": mediatype,
        "title": title,
        "description": description,
        "collection": collection,
    }
    extra_metadata = {}
    for key, value in (custom_metadata or {}).items():
        if key not in _REQUIRED_METADATA_KEYS:
            extra_metadata[key] = value
        elif value != required[key]:
            raise ValueError(
                f"Custom metadata '{key}' = '{value}' contradicts the parameter value "
                f"'{required[key]}'"
            )

    headers: dict[str, Any] = {
        "x-archive-meta-mediatype": mediatype,
        "x-archive-meta-title": _encode_header_value(title),
        "x-archive-meta-description": _encode_header_value(description),
        "x-archive-meta01-collection": collection,
        "x-amz-auto-make-bucket": "1",
        "x-archive-size-hint": total_bytes,
        "x-archive-interactive-priority": 1,
        "authorization": authorization,
    }
    if keep_old_version:
        headers["x-archive-keep-old-version"] = 1
    if delete_derived_files:
        headers["x-archive-cascade-delete"] = 1
    if skip_derive:
        headers["x-archive-queue-derive"] = 1

    for key, value in extra_metadata.items():
        if isinstance(value, list):
            for i, item in enumerate(value, start=1):
                headers[f"x-archive-meta{i:02d}-{key}"] = item
        else:
            headers[f"x-archive-meta-{key}"] = value

    return {k: str(v) for k, v in headers.items() if v is not None}


def upload_timeout(num_bytes: int) -> aiohttp.ClientTimeout:
    """The time limit for a request that uploads `num_bytes`."""
    return aiohttp.ClientTimeout(
        total=UPLOAD_TIME_MARGIN + num_bytes / UPLOAD_MIN_SPEED, sock_connect=60
    )


def _encode_header_value(value: str) -> str:
    """IA's way of sending non-ASCII text in a header: uri(<percent-encoded UTF-8>)."""
    encoded = urllib.parse.quote(value.replace("\r", "").encode("utf-8"))
    return f"uri({encoded})"


class IAClient:
    """
    Share one client between all workers: it limits how many upload
    connections are open at once. IA serves each connection at about 1 MB/s,
    so that limit sets the total upload speed. It starts at `max_connections`,
    drops when IA keeps answering 503 SlowDown to the same part (too many
    requests in flight; IA doesn't publish the number) unless
    `ignore_slowdowns`, and grows back while IA is happy.
    A large file uploads up to `connections_per_file` of its parts at once.
    set_limits() changes all three while running.
    Leave the keys empty for read-only use (get_info, verify_bucket).
    """

    total_bytes_uploaded = 0  # across all clients, for the speed display

    def __init__(
        self,
        access_key: str,
        secret_key: str,
        https_proxy: str | None = None,
        multipart_chunk_size: int = MULTIPART_PART_SIZE,
        max_connections: int = 32,
        connections_per_file: int = 8,
        ignore_slowdowns: bool = False,
    ) -> None:
        self._access_key = access_key
        self._secret_key = secret_key
        self._proxy = https_proxy
        self._multipart_chunk_size = multipart_chunk_size
        self._connections_per_file = connections_per_file
        self._ignore_slowdowns = ignore_slowdowns

        self._connection_limit = AdaptiveLimit(
            max_connections,
            grow_after=CONNECTION_REGROW_AFTER,
            on_change=_log_connection_limit_change,
        )
        self._authorization = f"LOW {access_key}:{secret_key}"
        self._default_headers = {
            "x-amz-auto-make-bucket": "1",
            "x-archive-interactive-priority": "1",
            "authorization": self._authorization,
        }

    async def set_limits(
        self, max_connections: int, connections_per_file: int, ignore_slowdowns: bool
    ) -> None:
        """New limits; files already uploading keep their connections_per_file."""
        if max_connections != self._connection_limit.maximum:
            await self._connection_limit.set_maximum(max_connections)
        self._connections_per_file = connections_per_file
        self._ignore_slowdowns = ignore_slowdowns

    # Reading
    ##

    async def get_info(self, bucket: str) -> dict[str, Any]:
        """The item's metadata API response: metadata in ['metadata'], files in ['files']."""
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"{METADATA_ENDPOINT}/{bucket}", proxy=self._proxy
            ) as resp:
                if resp.status != 200:
                    raise UploadError(
                        f"Get metadata of '{bucket}' failed with status {resp.status}"
                    )
                return await resp.json()

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(3))
    async def head_bucket(self, bucket: str) -> bool:
        """Whether the item exists."""
        async with aiohttp.ClientSession() as session:
            async with session.head(
                f"{S3_ENDPOINT}/{bucket}/", proxy=self._proxy
            ) as resp:
                return resp.status != 404

    async def verify_bucket(
        self, bucket: str, md5_by_filename: dict[str, str], timeout: int = 180
    ) -> tuple[list[str], dict[str, Any]]:
        """
        Check that the item holds files with the given MD5s.

        Returns (names of files that are missing or differ, the item's
        metadata). While IA is still processing the item, keeps checking for up
        to `timeout` seconds, then raises UploadError.
        """
        if not md5_by_filename:
            raise ValueError(f"No files given to verify in '{bucket}'")

        if not await self.head_bucket(bucket):
            return list(md5_by_filename), {}

        _logger.debug(f"Verifying bucket {bucket}, wait up to {timeout} seconds.")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            info = await self.get_info(bucket)
            if not info:  # the item exists but its metadata isn't available yet
                await asyncio.sleep(1)
                continue
            try:
                remote_md5s = {f["md5"] for f in info["files"]}
                missing = [
                    name
                    for name, md5 in md5_by_filename.items()
                    if md5 not in remote_md5s
                ]
                if not missing or not info.get("pending_tasks"):
                    return missing, info["metadata"]
            except KeyError:
                _logger.debug(f"Incomplete item info, waiting: {info}")
            await asyncio.sleep(10)

        message = f"Bucket '{bucket}' not ready after {timeout} seconds."
        _logger.debug(message)
        raise UploadError(message)

    # Uploading
    ##

    async def create_bucket(
        self,
        bucket: str,
        filepaths: list[str],
        meta_mediatype: str,
        meta_title: str,
        meta_description: str,
        meta_collection: str,  # "test_collection" items are deleted after 30 days
        custom_metadata: dict[str, Any] | None = None,
        multipart: bool = False,
    ) -> None:
        """Create the item and upload `filepaths` to it, named as they are locally."""
        for path in filepaths:
            if not os.path.exists(path):
                raise UploadError(f"File {path} does not exist")

        item_headers = build_item_headers(
            identifier=bucket,
            mediatype=meta_mediatype,
            title=meta_title,
            description=meta_description,
            collection=meta_collection,
            total_bytes=sum(os.path.getsize(path) for path in filepaths),
            authorization=self._authorization,
            custom_metadata=custom_metadata,
        )

        placeholder_path = await generate_placeholder()
        try:
            await self.upload_file(bucket, placeholder_path, headers=item_headers)

            if not multipart:
                await asyncio.gather(
                    *(self.upload_file(bucket, path) for path in filepaths)
                )
            else:
                for path in filepaths:
                    if os.path.getsize(path) < MULTIPART_MIN_FILE_SIZE:
                        await self.upload_file(bucket, path, item_headers)
                    else:
                        await self.multipart_upload_file(bucket, path, item_headers)
        finally:
            os.remove(placeholder_path)

        try:
            await self.delete_file(bucket, os.path.basename(placeholder_path))
        except Exception as e:
            _logger.warning(
                f"Could not delete the placeholder file from '{bucket}': {e}"
            )

        _logger.info(f"Uploaded {len(filepaths)} files to internet archive.")

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(3))
    async def upload_file(
        self, bucket: str, filepath: str, headers: dict[str, str] | None = None
    ) -> None:
        """Upload one file in a single request (to an existing item, or one `headers` create)."""
        url = f"{S3_ENDPOINT}/{bucket}/{os.path.basename(filepath)}"
        size = os.path.getsize(filepath)
        headers = {**(headers or self._default_headers), "Content-Length": str(size)}

        async with self._connection_limit:
            async with aiohttp.ClientSession(timeout=upload_timeout(size)) as session:
                async with session.put(
                    url,
                    headers=headers,
                    data=self._read_file(filepath),
                    proxy=self._proxy,
                ) as resp:
                    await self._check(resp, f"Uploading {filepath}")
        _logger.info(f"Successfully uploaded {filepath}.")

    async def multipart_upload_file(
        self, bucket: str, filepath: str, headers: dict[str, str] | None = None
    ) -> None:
        """
        Upload one file in parts of `multipart_chunk_size`, up to
        `connections_per_file` parts at once. If a part fails for good, the
        other parts are cancelled and the upload is aborted.
        """
        upload_id = await self._multipart_init(bucket, filepath, headers)
        try:
            total_size = os.path.getsize(filepath)
            num_parts = math.ceil(total_size / self._multipart_chunk_size)
            parts_in_flight = asyncio.Semaphore(self._connections_per_file)

            async def upload_part(
                part_number: int, start: int, end: int
            ) -> dict[str, Any]:
                async with parts_in_flight:
                    etag = await self._multipart_upload_part(
                        bucket, filepath, upload_id, part_number, start, end
                    )
                return {"part_number": part_number, "etag": etag}

            parts = await gather_or_cancel(
                *(
                    upload_part(part_number, start, end)
                    for part_number, (start, end) in enumerate(
                        byte_ranges(total_size, num_parts), start=1
                    )
                )
            )
            await self._multipart_complete(bucket, filepath, upload_id, parts)
        except Exception as e:
            try:
                await self._multipart_abort(
                    bucket, os.path.basename(filepath), upload_id
                )
            except Exception as abort_error:  # nothing more we can do
                _logger.exception(f"Abort failed. {abort_error}")
            _logger.exception(f"Error when multipart uploading file '{filepath}': {e}")
            raise UploadError("Multipart upload failed.") from e

        _logger.info(f"Multipart upload {filepath} to bucket '{bucket}' finished.")

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(3))
    async def delete_file(self, bucket: str, filename: str) -> None:
        """Delete one file from an item (items themselves can't be deleted)."""
        async with aiohttp.ClientSession() as session:
            async with session.delete(
                f"{S3_ENDPOINT}/{bucket}/{filename}",
                headers=self._default_headers,
                proxy=self._proxy,
            ) as resp:
                _logger.debug(f"delete request body: {await resp.text()}")
                resp.raise_for_status()

    # Multipart steps
    ##

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(3))
    async def _multipart_init(
        self, bucket: str, filepath: str, headers: dict[str, str] | None
    ) -> str:
        url = f"{S3_ENDPOINT}/{bucket}/{os.path.basename(filepath)}?uploads"
        headers = {
            **(headers or self._default_headers),
            "Content-Length": str(os.path.getsize(filepath)),
        }
        async with aiohttp.ClientSession() as session:
            async with self._connection_limit:
                async with session.post(
                    url, headers=headers, proxy=self._proxy
                ) as resp:
                    await self._check(resp, "Starting a multipart upload")
                    body = await resp.text()
                    _logger.debug(f"Multipart init resp : {body} ")
                    ns = {"ns": "http://s3.amazonaws.com/doc/2006-03-01/"}
                    return ElementTree.fromstring(body).find("ns:UploadId", ns).text

    async def _multipart_upload_part(
        self,
        bucket: str,
        filepath: str,
        upload_id: str,
        part_number: int,
        start: int,
        end: int,  # exclusive
        attempts: int = 20,
    ) -> str:
        """Upload bytes [start, end) of the file as one part; returns the part's ETag."""
        filename = os.path.basename(filepath)
        url = f"{S3_ENDPOINT}/{bucket}/{filename}?uploadId={upload_id}&partNumber={part_number}"
        headers = {**self._default_headers, "Content-Length": str(end - start)}

        refusals_in_a_row = 0
        for attempt in range(1, attempts + 1):
            try:
                async with aiohttp.ClientSession(
                    timeout=upload_timeout(end - start)
                ) as session:
                    async with self._connection_limit:
                        async with session.put(
                            url,
                            data=self._read_file(filepath, start=start, end=end),
                            headers=headers,
                            proxy=self._proxy,
                        ) as resp:
                            await self._check(
                                resp, f"Uploading part {part_number} of '{filename}'"
                            )
                            etag = resp.headers.get("ETag")
                            _logger.debug(
                                f"{part_number} is done, etag {etag}, chunksize {end - start}"
                            )
                            return etag
            except Exception as e:
                _logger.warning(
                    f"Multipart upload {filename} part {part_number} failed "
                    f"(attempt {attempt}/{attempts}): {type(e).__name__}: {e}"
                )
                refusals_in_a_row = (
                    refusals_in_a_row + 1 if isinstance(e, SlowDownError) else 0
                )
                if refusals_in_a_row >= SLOWDOWN_STRIKES and not self._ignore_slowdowns:
                    self._connection_limit.slow_down()
                if attempt < attempts:
                    await asyncio.sleep(_retry_delay(attempt))
        raise UploadError(
            f"Part {part_number} of '{filename}' failed {attempts} times."
        )

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(3))
    async def _multipart_complete(
        self, bucket: str, filepath: str, upload_id: str, parts: list[dict[str, Any]]
    ) -> str:
        url = (
            f"{S3_ENDPOINT}/{bucket}/{os.path.basename(filepath)}?uploadId={upload_id}"
        )
        xml = (
            "<CompleteMultipartUpload>"
            + "".join(
                f"<Part><PartNumber>{p['part_number']}</PartNumber><ETag>{p['etag']}</ETag></Part>"
                for p in parts
            )
            + "</CompleteMultipartUpload>"
        )
        headers = {**self._default_headers, "Content-Type": "application/xml"}
        timeout = aiohttp.ClientTimeout(total=MULTIPART_COMPLETE_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with self._connection_limit:
                async with session.post(
                    url, data=xml, headers=headers, proxy=self._proxy
                ) as resp:
                    await self._check(resp, "Completing a multipart upload")
                    text = await resp.text()
                    _logger.debug(
                        f"Complete upload request resp : {text} with status {resp.status}"
                    )
                    return text

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(3))
    async def _multipart_abort(self, bucket: str, filename: str, upload_id: str) -> str:
        url = f"{S3_ENDPOINT}/{bucket}/{filename}?uploadId={upload_id}"
        async with aiohttp.ClientSession() as session:
            async with self._connection_limit:
                async with session.delete(
                    url, proxy=self._proxy, headers=self._default_headers
                ) as resp:
                    text = await resp.text()
                    _logger.info(f"Multipart upload aborted with msg : '{text}'")
                    if resp.status >= 400:
                        raise UploadError(f"Bad status code {resp.status}")
                    return text

    async def _check(self, resp: aiohttp.ClientResponse, what: str) -> None:
        """
        Raise UploadError for an error response, SlowDownError for a 503
        SlowDown (too many requests in flight).
        """
        if resp.status < 400:
            return
        text = await resp.text()
        if resp.status == 503 and "SlowDown" in text:
            raise SlowDownError(f"{what}: IA asked to slow down (503 SlowDown)")
        raise UploadError(f"{what} failed with status {resp.status}: {text[:300]}")

    @staticmethod
    async def _read_file(
        path: str, chunk_size: int = 1024**2, start: int = 0, end: int | None = None
    ) -> AsyncIterator[bytes]:
        """Stream bytes [start, end) of the file (to the end if `end` is None)."""
        async with aiofiles.open(path, "rb") as f:
            await f.seek(start)
            position = start
            while end is None or position < end:
                read_size = (
                    chunk_size if end is None else min(chunk_size, end - position)
                )
                chunk = await f.read(read_size)
                if not chunk:
                    break
                IAClient.total_bytes_uploaded += len(chunk)
                position += len(chunk)
                yield chunk


async def generate_placeholder() -> str:
    """
    Write a placeholder file for creating an item and return its path.

    A blank or trivially simple file trips IA's spam filter and the item isn't
    created, so the placeholder is a random selection of paragraphs from Alice
    in Wonderland and the Bible (assets/).
    """
    async with aiofiles.open(proj_path("assets/aiw.txt"), mode="r") as f:
        aiw_text = await f.read()
    async with aiofiles.open(proj_path("assets/pg10.txt"), mode="r") as f:
        pg10_text = await f.read()

    paragraphs = (aiw_text + pg10_text).split("\n\n")
    random.shuffle(paragraphs)
    paragraphs = random.choices(
        paragraphs, k=int(len(paragraphs) * random.uniform(0.6, 0.9))
    )

    fd, path = tempfile.mkstemp(prefix="ph_", suffix=".dat")
    os.close(fd)
    async with aiofiles.open(path, mode="wb") as f:
        await f.write("\n\n".join(paragraphs).encode("utf-8"))
    return path


def _retry_delay(attempt: int) -> float:
    """Seconds to wait before retrying a part after its `attempt`-th failure."""
    return min(2**attempt, 60)


def _log_connection_limit_change(old: int, new: int) -> None:
    if new < old:
        _logger.info(f"IA keeps asking to slow down: upload connections {old} -> {new}")
    else:
        _logger.info(f"No slow-downs lately: upload connections {old} -> {new}")
