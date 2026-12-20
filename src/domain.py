from typing import Any, TypedDict


class MetaInfo(TypedDict):
    linkType: str
    category: str
    downloadType: str
    downloadId: str  # unique
    name: str
    productName: str
    releaseDate: str
    version: str
    platformVersion: str
    productFamilies: list[str]
    platformName: str
    checksumFormat: str
    description: str
    extra: dict[str, Any]


class DownloadInfo(TypedDict):
    id: str
    url: str
    checksumUrl: str
    cookies: dict[str, str]


class QueueItem(TypedDict):
    meta: MetaInfo
    download: DownloadInfo
