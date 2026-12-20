"""The interface every download source implements."""

from typing import Protocol

from domain import DownloadInfo, MetaInfo


class Source(Protocol):
    name: str  # domain.SOURCE_NVIDIA or domain.SOURCE_AWS_S3

    async def is_logged_in(self) -> bool:
        """Whether list_meta() and get_download_url() will work without login()."""

    async def login(self) -> None: ...

    async def list_meta(self) -> list[MetaInfo]:
        """Every file the source offers."""

    async def get_download_url(self, download_id: str) -> DownloadInfo | None:
        """Where to download the file now, or None if the source doesn't know it."""

    async def close(self) -> None:
        """Release network sessions."""
