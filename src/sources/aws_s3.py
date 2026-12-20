"""
NVIDIA's public cloud-gaming driver bucket on AWS S3.

The bucket listing is read from the two JSON files configured under aws_s3
(the output of `aws s3api list-objects` for the Linux and Windows prefixes),
so this source needs no login. Each file's ETag is its downloadId; files with
the same ETag (identical content) are only archived once.
"""

import json
import os
from pathlib import Path
from typing import Any, Literal, TypedDict

from app_config import AwsS3Config
from domain import S3_GAMING_TYPE, SOURCE_AWS_S3, DownloadInfo, MetaInfo
from logger import get_logger
from utils.files import proj_path

_logger = get_logger(__name__)


class S3GamingExtra(TypedDict):
    type: Literal["S3 Gaming"]  # domain.S3_GAMING_TYPE
    content: dict[str, Any]  # the S3 listing entry


class AwsS3:
    name = SOURCE_AWS_S3
    BASE_URL = "https://nvidia-gaming.s3.amazonaws.com/"

    def __init__(self, config: AwsS3Config) -> None:
        listing = [
            *self._read_listing(config.linux_json_path, platform_name="Linux"),
            *self._read_listing(config.windows_json_path, platform_name="Windows"),
        ]
        # Sorted so that which duplicate wins doesn't depend on listing order.
        listing.sort(
            key=lambda item: (
                _etag(item[1]),
                Path(item[1]["Key"]).name,
                item[0],
                item[1]["Key"],
            )
        )

        self._entries_by_etag: dict[str, dict[str, Any]] = {}
        self._meta: list[MetaInfo] = []
        for platform_name, entry in listing:
            etag = _etag(entry)
            if etag in self._entries_by_etag:
                _logger.warning(
                    f"Skipping duplicate AWS S3 ETag '{etag}' for '{entry['Key']}'."
                )
                continue
            self._entries_by_etag[etag] = entry
            self._meta.append(_to_meta(entry, etag, platform_name))

        _logger.info(f"Loaded {len(self._meta)} AWS S3 gaming driver entries.")

    async def list_meta(self) -> list[MetaInfo]:
        return self._meta

    async def is_logged_in(self) -> bool:
        return True  # public bucket

    async def login(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def get_download_url(self, download_id: str) -> DownloadInfo | None:
        entry = self._entries_by_etag.get(download_id)
        if not entry:
            return None
        return {
            "id": download_id,
            "url": self.BASE_URL + entry["Key"],
            "checksumUrl": "",
            "cookies": {},
        }

    @staticmethod
    def _read_listing(
        json_path: str, platform_name: str
    ) -> list[tuple[str, dict[str, Any]]]:
        """(platform, S3 entry) for every file (not folder) in the listing."""
        path = json_path if os.path.isabs(json_path) else proj_path(json_path)
        with open(path, "r") as f:
            contents = json.load(f).get("Contents", [])
        return [
            (platform_name, entry)
            for entry in contents
            if entry.get("Key") and not entry["Key"].endswith("/")
        ]


def _etag(entry: dict[str, Any]) -> str:
    return str(entry.get("ETag", "")).strip('"')


def _to_meta(entry: dict[str, Any], etag: str, platform_name: str) -> MetaInfo:
    filename = Path(entry["Key"]).name
    extra: S3GamingExtra = {"type": S3_GAMING_TYPE, "content": entry}
    return {
        "linkType": "",
        "category": "GamingDriver",
        "downloadType": "",
        "downloadId": etag,
        "name": filename,
        "productName": "",
        "releaseDate": str(entry.get("LastModified", ""))[:10],
        "version": "",
        "platformVersion": "",
        "productFamilies": [],
        "platformName": platform_name,
        "checksumFormat": "",
        "description": filename,
        "extra": extra,
    }
