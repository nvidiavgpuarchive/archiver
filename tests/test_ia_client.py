import asyncio

import pytest
import pytest_asyncio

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


class FakeS3Server:
    """Records each request as (method, path with query, lower-cased headers)."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        # Request targets to misbehave on, once each (or once per entry of a
        # list): "fail" answers 500, "hang" never answers, "slowdown" answers
        # 503 SlowDown.
        self.misbehave: dict[str, str | list[str]] = {}
        self.part_delay = 0.0  # seconds each part upload takes
        self.parts_in_flight = 0
        self.max_parts_in_flight = 0
        self.complete_bodies: list[bytes] = []

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        request_line, *header_lines = head.strip().split("\r\n")
        method, target, _ = request_line.split(" ")
        headers = {
            k.strip().lower(): v.strip()
            for k, v in (line.split(":", 1) for line in header_lines)
        }
        # The multipart init sends the file's Content-Length but no body.
        body_in = b""
        if "content-length" in headers and not target.endswith("?uploads"):
            body_in = await reader.readexactly(int(headers["content-length"]))
        self.requests.append((method, target, headers))
        if method == "POST" and "uploadId=" in target:
            self.complete_bodies.append(body_in)
        if "partNumber=" in target:
            self.parts_in_flight += 1
            self.max_parts_in_flight = max(
                self.max_parts_in_flight, self.parts_in_flight
            )
            await asyncio.sleep(self.part_delay)
            self.parts_in_flight -= 1

        for pattern, hows in list(self.misbehave.items()):
            if pattern in target:
                how, *rest = hows if isinstance(hows, list) else [hows]
                if rest:
                    self.misbehave[pattern] = rest
                else:
                    del self.misbehave[pattern]
                if how == "hang":
                    await asyncio.sleep(3600)
                if how == "slowdown":
                    body = (
                        b"<Error><Code>SlowDown</Code><Message>Please reduce your request "
                        b"concurrency.</Message></Error>"
                    )
                    writer.write(
                        b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: "
                        + str(len(body)).encode()
                        + b"\r\n\r\n"
                        + body
                    )
                    await writer.drain()
                    writer.close()
                    return
                writer.write(
                    b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 0\r\n\r\n"
                )
                await writer.drain()
                writer.close()
                return

        body = b""
        extra = ""
        if target.endswith("?uploads"):
            body = (
                b'<InitiateMultipartUploadResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                b"<UploadId>upload-1</UploadId></InitiateMultipartUploadResult>"
            )
        elif "partNumber=" in target:
            extra = f'ETag: "etag-{target.split("partNumber=")[1]}"\r\n'
        writer.write(
            f"HTTP/1.1 200 OK\r\n{extra}Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()


@pytest_asyncio.fixture
async def fake_s3(monkeypatch: pytest.MonkeyPatch) -> FakeS3Server:
    fake = FakeS3Server()
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    monkeypatch.setattr(
        ia_client,
        "S3_ENDPOINT",
        f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
    )
    yield fake
    server.close()


async def create_item(client: IAClient, paths: list[str], multipart: bool) -> None:
    assert ia_client.S3_ENDPOINT.startswith(
        "http://127.0.0.1:"
    ), "must not hit the real IA"
    await client.create_bucket(
        bucket="nvgpu_test-item",
        filepaths=paths,
        meta_mediatype="software",
        meta_title="Title",
        meta_description="desc",
        meta_collection="test_collection",
        custom_metadata={"version": "17.1"},
        multipart=multipart,
    )


@pytest.mark.asyncio
async def test_create_bucket(
    fake_s3: FakeS3Server, tmp_path: pytest.TempPathFactory
) -> None:
    paths = []
    for name, size in [("a.bin", 1000), ("b.bin", 2000)]:
        path = tmp_path / name
        path.write_bytes(b"x" * size)
        paths.append(str(path))

    await create_item(IAClient("key", "secret"), paths, multipart=False)

    (method, target, headers), *uploads, delete = fake_s3.requests
    placeholder = target.rsplit("/", 1)[1]
    assert method == "PUT" and placeholder.startswith("ph_")
    assert headers["x-archive-meta-version"] == "17.1"
    assert headers["x-archive-meta01-collection"] == "test_collection"
    assert sorted((m, t, h["content-length"]) for m, t, h in uploads) == [
        ("PUT", "/nvgpu_test-item/a.bin", "1000"),
        ("PUT", "/nvgpu_test-item/b.bin", "2000"),
    ]
    assert all("x-archive-meta-version" not in h for _, _, h in uploads)
    assert delete[:2] == ("DELETE", f"/nvgpu_test-item/{placeholder}")
    assert "content-length" not in delete[2] or delete[2]["content-length"] == "0"


@pytest.mark.asyncio
async def test_create_bucket_multipart(
    fake_s3: FakeS3Server, tmp_path: pytest.TempPathFactory
) -> None:
    path = tmp_path / "big.bin"
    path.write_bytes(b"x" * 9 * 1024**2)
    client = IAClient("key", "secret", multipart_chunk_size=3 * 1024**2)

    await create_item(client, [str(path)], multipart=True)

    calls = [(m, t, h.get("content-length")) for m, t, h in fake_s3.requests]
    assert calls[0][0] == "PUT" and "/ph_" in calls[0][1]
    assert calls[1] == ("POST", "/nvgpu_test-item/big.bin?uploads", str(9 * 1024**2))
    assert sorted(calls[2:5]) == [  # parts upload in parallel, in any order
        (
            "PUT",
            f"/nvgpu_test-item/big.bin?uploadId=upload-1&partNumber={n}",
            str(3 * 1024**2),
        )
        for n in (1, 2, 3)
    ]
    method, target, _ = calls[5]
    assert (method, target) == ("POST", "/nvgpu_test-item/big.bin?uploadId=upload-1")
    assert calls[6][0] == "DELETE" and "/ph_" in calls[6][1]
    assert len(calls) == 7


def test_upload_time_limit_grows_with_size() -> None:
    small, part = ia_client.upload_timeout(0), ia_client.upload_timeout(64 * 1024**2)
    assert small.total == ia_client.UPLOAD_TIME_MARGIN
    assert (
        part.total
        == ia_client.UPLOAD_TIME_MARGIN + 64 * 1024**2 / ia_client.UPLOAD_MIN_SPEED
    )
    assert part.total > 300  # longer than aiohttp's 5-minute default


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["fail", "hang", "slowdown"])
async def test_failed_or_stalled_part_is_retried(
    how: str,
    fake_s3: FakeS3Server,
    tmp_path: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # So that "hang" hits the time limit after about 2 seconds:
    monkeypatch.setattr(ia_client, "UPLOAD_TIME_MARGIN", 2)
    monkeypatch.setattr(ia_client, "UPLOAD_MIN_SPEED", 10**9)
    path = tmp_path / "big.bin"
    path.write_bytes(b"x" * 9 * 1024**2)
    fake_s3.misbehave = {"partNumber=2": how}
    client = IAClient("key", "secret", multipart_chunk_size=3 * 1024**2)

    await create_item(client, [str(path)], multipart=True)

    part_requests = [
        t.rsplit("=", 1)[1] for _, t, _ in fake_s3.requests if "partNumber=" in t
    ]
    assert sorted(part_requests) == ["1", "2", "2", "3"]
    assert any(
        t.endswith("?uploadId=upload-1") for m, t, _ in fake_s3.requests if m == "POST"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "max_connections, per_file, expected_parallel", [(32, 3, 3), (2, 8, 2), (32, 1, 1)]
)
async def test_parts_upload_in_parallel_within_limits(
    max_connections: int,
    per_file: int,
    expected_parallel: int,
    fake_s3: FakeS3Server,
    tmp_path: pytest.TempPathFactory,
) -> None:
    import re

    path = tmp_path / "big.bin"
    path.write_bytes(b"x" * 12 * 1024**2)  # 6 parts of 2 MB
    fake_s3.part_delay = 0.3
    client = IAClient(
        "key",
        "secret",
        multipart_chunk_size=2 * 1024**2,
        max_connections=max_connections,
        connections_per_file=per_file,
    )

    await create_item(client, [str(path)], multipart=True)

    assert fake_s3.max_parts_in_flight == expected_parallel
    (complete,) = fake_s3.complete_bodies
    assert re.findall(rb"<PartNumber>(\d+)</PartNumber>", complete) == [
        b"1",
        b"2",
        b"3",
        b"4",
        b"5",
        b"6",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusals, ignore_slowdowns, expected_limit",
    [(1, False, 16), (2, False, 16), (3, False, 12), (3, True, 16)],
)
async def test_repeated_slowdowns_lower_the_connection_limit(
    refusals: int,
    ignore_slowdowns: bool,
    expected_limit: int,
    fake_s3: FakeS3Server,
    tmp_path: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ia_client, "_retry_delay", lambda attempt: 0)
    path = tmp_path / "big.bin"
    path.write_bytes(b"x" * 9 * 1024**2)
    fake_s3.misbehave = {"partNumber=2": ["slowdown"] * refusals}
    client = IAClient(
        "key",
        "secret",
        multipart_chunk_size=3 * 1024**2,
        max_connections=16,
        ignore_slowdowns=ignore_slowdowns,
    )

    await create_item(client, [str(path)], multipart=True)

    assert client._connection_limit.current == expected_limit
    assert len(fake_s3.complete_bodies) == 1  # the upload still completed


@pytest.mark.asyncio
async def test_set_limits_while_running() -> None:
    client = IAClient("key", "secret", max_connections=16, connections_per_file=4)
    client._connection_limit.slow_down()
    assert client._connection_limit.current == 12

    await client.set_limits(24, 2, ignore_slowdowns=True)
    assert client._connection_limit.maximum == client._connection_limit.current == 24
    assert client._connections_per_file == 2
    assert client._ignore_slowdowns
