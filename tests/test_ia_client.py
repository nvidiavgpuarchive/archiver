import asyncio

import pytest

import ia_client
from ia_client import IAClient, build_item_headers

ITEM = dict(
    identifier="nvgpu_test-item",
    mediatype="software",
    title="Tïtle",
    description="desc",
    collection="test_collection",
    total_bytes=10,
    authorization="LOW a:b",
)


def test_item_headers() -> None:
    headers = build_item_headers(
        **ITEM,
        custom_metadata={"version": "17.1", "productFamilies": ["vGPU", "NVAIE"]},
    )
    assert headers["x-archive-meta-title"] == "uri(T%C3%AFtle)"
    assert headers["x-archive-meta-version"] == "17.1"
    assert headers["x-archive-meta01-productFamilies"] == "vGPU"
    assert headers["x-archive-meta02-productFamilies"] == "NVAIE"
    assert headers["x-archive-size-hint"] == "10"


def test_item_headers_reject_conflicting_metadata() -> None:
    with pytest.raises(ValueError):
        build_item_headers(**ITEM, custom_metadata={"title": "something else"})


def test_item_headers_leave_custom_metadata_alone() -> None:
    custom = {"description": "desc", "version": "1"}
    build_item_headers(**ITEM, custom_metadata=custom)
    assert custom == {"description": "desc", "version": "1"}


@pytest.mark.parametrize(
    "identifier", ["bad", "_starts_with_underscore", "has space x"]
)
def test_item_headers_reject_bad_identifiers(identifier: str) -> None:
    with pytest.raises(ValueError):
        build_item_headers(**(ITEM | {"identifier": identifier}))


@pytest.mark.asyncio
async def test_upload_does_not_change_default_headers(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: list[str] = []

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        length = next(
            int(line.split(":")[1])
            for line in head.split("\r\n")
            if line.lower().startswith("content-length")
        )
        await reader.readexactly(length)
        received.append(head.split(" ")[0])
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(ia_client, "S3_ENDPOINT", f"http://127.0.0.1:{port}")

    path = tmp_path / "file.bin"
    path.write_bytes(b"x" * 1000)
    client = IAClient("key", "secret")
    defaults_before = dict(client._default_headers)

    await client.upload_file("item", str(path))

    assert received == ["PUT"]
    assert client._default_headers == defaults_before
    server.close()
