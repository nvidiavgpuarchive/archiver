import asyncio
import os

import pytest

from utils.aio import gather_or_cancel
from utils.files import byte_ranges
from utils.formatting import drop_empty_values, format_size
from utils.timing import Every


@pytest.mark.asyncio
async def test_gather_or_cancel_stops_the_others_on_failure() -> None:
    slow_was_cancelled = asyncio.Event()

    async def slow() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            slow_was_cancelled.set()
            raise

    async def failing() -> None:
        await asyncio.sleep(0.01)
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await gather_or_cancel(slow(), failing())
    assert slow_was_cancelled.is_set()


@pytest.mark.asyncio
async def test_gather_or_cancel_returns_results_in_order() -> None:
    async def value(v: int) -> int:
        await asyncio.sleep(0.01 * (3 - v))
        return v

    assert await gather_or_cancel(value(1), value(2)) == [1, 2]


def test_byte_ranges_cover_everything() -> None:
    assert byte_ranges(10, 3) == [(0, 4), (4, 7), (7, 10)]
    assert byte_ranges(2, 4) == [(0, 1), (1, 2), (2, 2), (2, 2)]


def test_format_size() -> None:
    assert format_size(0) == "0 bytes"
    assert format_size(1536, long=False) == "1.5 KB"
    assert format_size(3 * 1024**3) == "3.0 gigabytes"


def test_drop_empty_values() -> None:
    data = {"a": "", "b": None, "c": {"d": ""}, "e": ["x", ""], "f": 0, "g": "keep"}
    assert drop_empty_values(data) == {"e": ["x"], "g": "keep"}


def test_every() -> None:
    every = Every(1000)
    assert every.due()
    assert not every.due()
    every.make_due()
    assert every.due()


def test_hash_file_matches_hashlib(tmp_path: pytest.TempPathFactory) -> None:
    import hashlib

    from utils import hashing

    data = os.urandom(3 * 1024 * 1024 + 123)
    path = tmp_path / "data.bin"
    path.write_bytes(data)
    algorithms = [hashlib.md5, hashlib.sha256, hashlib.blake2b]
    original_read_size = hashing.READ_SIZE
    hashing.READ_SIZE = 1024 * 1024  # several pieces, the last one partial
    try:
        digests = hashing.hash_file(str(path), algorithms)
    finally:
        hashing.READ_SIZE = original_read_size
    assert digests == {a().name: a(data).hexdigest() for a in algorithms}


def test_use_system_ca_bundle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pytest.TempPathFactory
) -> None:
    import ssl

    from utils import tls

    bundle = tmp_path / "bundle.crt"
    bundle.write_text("")
    monkeypatch.setenv("SSL_CERT_FILE", "")  # unset, but restored after the test
    monkeypatch.setattr(
        tls, "_SYSTEM_CA_BUNDLES", [str(tmp_path / "missing"), str(bundle)]
    )
    paths = ssl.get_default_verify_paths()

    monkeypatch.setattr(
        ssl,
        "get_default_verify_paths",
        lambda: paths._replace(openssl_cafile=str(bundle)),
    )
    tls.use_system_ca_bundle()
    assert os.environ["SSL_CERT_FILE"] == ""  # Python's default exists: leave it

    monkeypatch.setattr(
        ssl,
        "get_default_verify_paths",
        lambda: paths._replace(openssl_cafile="/nonexistent"),
    )
    tls.use_system_ca_bundle()
    assert os.environ["SSL_CERT_FILE"] == str(bundle)


@pytest.mark.asyncio
@pytest.mark.parametrize("seven_zip", [True, False], ids=["7z", "python"])
async def test_zip_crc_check(
    seven_zip: bool, tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import zipfile

    from utils import files

    if seven_zip and shutil.which("7z") is None:
        pytest.skip("needs 7z")
    if not seven_zip:
        monkeypatch.setattr(files.shutil, "which", lambda name: None)

    good = tmp_path / "good.zip"
    with zipfile.ZipFile(good, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("a.txt", "hello " * 10000)
        z.writestr("b.bin", os.urandom(50000))
    bad = tmp_path / "bad.zip"
    data = bytearray(good.read_bytes())
    data[300:340] = b"\x00" * 40  # damage compressed data of the first member
    bad.write_bytes(bytes(data))

    assert await files.zip_crc_ok(str(good))
    assert not await files.zip_crc_ok(str(bad))
