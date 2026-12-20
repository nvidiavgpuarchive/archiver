"""
Data passed between the sources, the main loop and the workers.

Field names in MetaInfo and DownloadInfo are camelCase because they mirror
NVIDIA's licensing API (and are stored that way in the database and the
published index); everything else in the code base is snake_case.
"""

from typing import Any, TypedDict

# Names of the places drivers come from; see the sources package.
SOURCE_NVIDIA = "nvidia"
SOURCE_AWS_S3 = "aws_s3"

# AWS S3 entries carry {"type": S3_GAMING_TYPE, "content": <S3 listing entry>}
# in MetaInfo.extra; that marker is how an entry's source is recognised.
S3_GAMING_TYPE = "S3 Gaming"


class MetaInfo(TypedDict):
    """One downloadable file as listed by a source."""

    linkType: str
    category: str  # "Driver", "NonDriver" or "GamingDriver"
    downloadType: str
    downloadId: str  # unique across all sources
    name: str
    productName: str
    releaseDate: str  # YYYY-MM-DD
    version: str
    platformVersion: str
    productFamilies: list[str]
    platformName: str
    checksumFormat: str
    description: str
    extra: dict[str, Any]


class DownloadInfo(TypedDict):
    """Where to download a MetaInfo's file from right now (URLs may expire)."""

    id: str
    url: str
    checksumUrl: str  # "" when the source has no checksum file
    cookies: dict[str, str]


class QueueItem(TypedDict):
    meta: MetaInfo
    download: DownloadInfo
