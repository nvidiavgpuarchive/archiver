"""
End-to-end runs of the sync pipeline without touching the network: a fake
source lists files served by a local HTTP server, and a fake Internet
Archive client records uploads in memory.
"""

import asyncio
import dataclasses
import functools
import hashlib
import http.server
import os
import threading
import zipfile
from collections.abc import Iterator
from typing import Any

import pytest
from conftest import make_meta, s3_meta
from ranged_handler import RangeRequestHandler

import app
import db
from app_config import (
    AppConfig,
    AwsS3Config,
    BlacklistConfig,
    DownloaderConfig,
    GlobalConfig,
    IAConfig,
    ImapConfig,
    LiveConfig,
    NvidiaPortalConfig,
)
from db import VerificationState
from domain import SOURCE_AWS_S3, SOURCE_NVIDIA, DownloadInfo, MetaInfo
from worker import Worker, WorkerPool


class FakeSource:
    name = SOURCE_NVIDIA

    def __init__(self, files: dict[str, str]) -> None:
        self._urls = files  # downloadId -> URL

    async def is_logged_in(self) -> bool:
        return True

    async def login(self) -> None:
        pass

    async def list_meta(self) -> list[MetaInfo]:
        return [make_meta(download_id) for download_id in self._urls]

    async def get_download_url(self, download_id: str) -> DownloadInfo:
        return {
            "id": download_id,
            "url": self._urls[download_id],
            "checksumUrl": "",
            "cookies": {},
        }

    async def close(self) -> None:
        pass


class FakeIAClient:
    """Keeps uploaded items in memory: {identifier: {"md5s": set, "metadata": dict}}."""

    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    async def verify_bucket(
        self, bucket: str, md5_by_filename: dict[str, str], timeout: int = 180
    ) -> tuple[list[str], dict[str, Any]]:
        item = self.items.get(bucket)
        if not item:
            return list(md5_by_filename), {}
        missing = [
            name for name, md5 in md5_by_filename.items() if md5 not in item["md5s"]
        ]
        return missing, {"identifier": bucket}

    async def create_bucket(
        self, bucket: str, filepaths: list[str], **metadata: Any
    ) -> None:
        md5s = set()
        for path in filepaths:
            with open(path, "rb") as f:
                md5s.add(hashlib.md5(f.read()).hexdigest())
        self.items[bucket] = {"md5s": md5s, "metadata": metadata}


@pytest.fixture
def file_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, str]]:
    """(folder to put files in, base URL serving it)."""
    folder = str(tmp_path_factory.mktemp("served"))
    handler = functools.partial(RangeRequestHandler, directory=folder)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield folder, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    thread.join()


def make_zip(folder: str, name: str) -> str:
    path = os.path.join(folder, name)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("README.txt", f"contents of {name}\n" * 100)
        z.writestr("driver.bin", os.urandom(4096))
    return path


def make_config(
    download_dir: str, num_workers: int = 2, blacklist: frozenset[str] = frozenset()
) -> LiveConfig:
    settings = make_settings(download_dir, num_workers)
    return LiveConfig(
        dataclasses.replace(settings, nvidia_blacklist=BlacklistConfig(blacklist))
    )


def make_settings(download_dir: str, num_workers: int = 2) -> AppConfig:
    return AppConfig(
        global_=GlobalConfig(
            download_dir=download_dir, https_proxy="", num_workers=num_workers
        ),
        nvidia_portal=NvidiaPortalConfig("", ""),
        downloader=DownloaderConfig(num_chunks=4),
        imap=ImapConfig("", 0, "", ""),
        ia=IAConfig(
            s3_access_key="",
            s3_secret_key="",
            bucket_prefix="nvgpu_",
            collection="test_collection",
            common_description="<p>test</p>",
            use_proxy=False,
        ),
        aws_s3=AwsS3Config("", ""),
    )


@pytest.mark.asyncio
async def test_sync_archives_and_verifies_everything(
    empty_db: None, file_server: tuple[str, str], tmp_path: pytest.TempPathFactory
) -> None:
    folder, base_url = file_server
    make_zip(folder, "driver-a.zip")
    make_zip(folder, "driver-b.zip")
    source = FakeSource(
        {"a": f"{base_url}/driver-a.zip", "b": f"{base_url}/driver-b.zip"}
    )
    ia = FakeIAClient()
    download_dir = str(tmp_path / "downloads")

    await asyncio.wait_for(
        app.run_sync(
            source,
            make_config(download_dir),
            uploader=ia,
            verifier_client=ia,
            verify_every=1,
        ),
        timeout=60,
    )

    states = db.get_states_count()
    assert states[VerificationState.COMPLETE] == 2
    assert len(ia.items) == 2
    item = next(iter(ia.items.values()))
    assert item["metadata"]["meta_collection"] == "test_collection"
    assert "checksum-sha256" in item["metadata"]["custom_metadata"]
    assert "README.txt" in item["metadata"]["meta_description"]  # zip file listing
    assert os.listdir(download_dir) == []  # working folders cleaned up

    dump = db.dump_completed_to_json()
    assert {e["meta"]["downloadId"] for e in dump.values()} == {"a", "b"}


@pytest.mark.asyncio
async def test_sync_skips_blacklisted_drivers_and_finishes(
    empty_db: None, file_server: tuple[str, str], tmp_path: pytest.TempPathFactory
) -> None:
    folder, base_url = file_server
    make_zip(folder, "driver-a.zip")
    source = FakeSource(
        {"a": f"{base_url}/driver-a.zip", "gone": f"{base_url}/missing.zip"}
    )
    ia = FakeIAClient()

    await asyncio.wait_for(
        app.run_sync(
            source,
            make_config(str(tmp_path / "downloads"), blacklist=frozenset({"gone"})),
            uploader=ia,
            verifier_client=ia,
            verify_every=1,
        ),
        timeout=60,
    )

    assert db.get_states_count()[VerificationState.COMPLETE] == 1
    assert len(ia.items) == 1  # "gone" was never tried


@pytest.mark.asyncio
async def test_sync_does_not_wait_for_the_other_sources_drivers(
    empty_db: None, file_server: tuple[str, str], tmp_path: pytest.TempPathFactory
) -> None:
    # An AWS driver that failed before: an NVIDIA sync neither retries it nor
    # waits for it (it used to wait forever).
    db.sync_meta_to_db([s3_meta("gaming")], SOURCE_AWS_S3)
    db.reserve_archive_entry("gaming", "item_gaming")
    db.mark_incomplete("item_gaming")
    folder, base_url = file_server
    make_zip(folder, "driver-a.zip")
    ia = FakeIAClient()

    await asyncio.wait_for(
        app.run_sync(
            FakeSource({"a": f"{base_url}/driver-a.zip"}),
            make_config(str(tmp_path / "downloads")),
            uploader=ia,
            verifier_client=ia,
            verify_every=1,
        ),
        timeout=60,
    )

    states = db.get_states_count()
    assert states[VerificationState.COMPLETE] == 1
    assert states[VerificationState.INCOMPLETE] == 1  # the AWS one, untouched


@pytest.mark.asyncio
async def test_failed_download_marks_entry_incomplete(
    empty_db: None, file_server: tuple[str, str], tmp_path: pytest.TempPathFactory
) -> None:
    _, base_url = file_server
    db.sync_meta_to_db([make_meta("missing")], SOURCE_NVIDIA)
    download_dir = str(tmp_path / "downloads")
    os.mkdir(download_dir)
    ia = FakeIAClient()

    queue: asyncio.Queue = asyncio.Queue()
    worker = await Worker(0, queue, make_config(download_dir), ia).start()
    await queue.put(
        {
            "meta": make_meta("missing"),
            "download": {
                "id": "missing",
                "url": f"{base_url}/missing.zip",  # 404
                "checksumUrl": "",
                "cookies": {},
            },
        }
    )
    for _ in range(100):
        await asyncio.sleep(0.1)
        if db.get_states_count()[VerificationState.INCOMPLETE] == 1:
            break
    await worker.stop()

    assert db.get_states_count()[VerificationState.INCOMPLETE] == 1
    assert ia.items == {}
    assert os.listdir(download_dir) == []


@pytest.mark.asyncio
async def test_corrupt_zip_is_not_uploaded(
    empty_db: None, file_server: tuple[str, str], tmp_path: pytest.TempPathFactory
) -> None:
    folder, base_url = file_server
    path = make_zip(folder, "broken.zip")
    with open(path, "r+b") as f:  # flip bytes inside the compressed data
        f.seek(200)
        f.write(b"\xff" * 64)
    db.sync_meta_to_db([make_meta("broken")], SOURCE_NVIDIA)
    download_dir = str(tmp_path / "downloads")
    os.mkdir(download_dir)
    ia = FakeIAClient()

    queue: asyncio.Queue = asyncio.Queue()
    worker = await Worker(0, queue, make_config(download_dir), ia).start()
    await queue.put(
        {
            "meta": make_meta("broken"),
            "download": {
                "id": "broken",
                "url": f"{base_url}/broken.zip",
                "checksumUrl": "",
                "cookies": {},
            },
        }
    )
    for _ in range(100):
        await asyncio.sleep(0.1)
        if db.get_states_count()[VerificationState.INCOMPLETE] == 1:
            break
    await worker.stop()

    assert db.get_states_count()[VerificationState.INCOMPLETE] == 1
    assert ia.items == {}


@pytest.mark.asyncio
async def test_worker_pool_grows_and_retires_idle_workers(
    tmp_path: pytest.TempPathFactory,
) -> None:
    queue: asyncio.Queue = asyncio.Queue()
    pool = WorkerPool(queue, make_config(str(tmp_path)), FakeIAClient())
    shown = pool.workers  # what the status bar holds on to

    await pool.resize(2)
    await pool.resize(5)
    assert len(shown) == 5
    assert [w._worker_id for w in shown] == [0, 1, 2, 3, 4]

    await pool.resize(3)
    assert len(shown) == 3
    retired = pool._retiring
    await asyncio.wait_for(
        asyncio.gather(*(w._task for w in retired if w._task)), timeout=5
    )  # idle workers stop on their own within a second
    assert all(not w.is_idle() and not w.is_active() for w in retired)

    await pool.stop()
