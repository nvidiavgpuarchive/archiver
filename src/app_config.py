"""Reads config/config.yaml (see config.example/config.yaml) into typed, read-only settings."""

from dataclasses import dataclass
from functools import lru_cache
from os import PathLike
from typing import Any

import yaml

from utils.files import proj_path


@dataclass(frozen=True)
class GlobalConfig:
    download_dir: str
    https_proxy: str
    num_workers: int


@dataclass(frozen=True)
class NvidiaPortalConfig:
    nvidia_username: str
    nvidia_password: str
    # A Chrome/Chromium for logging in, instead of Playwright's own browser
    # (needed where that can't run, e.g. NixOS). Empty: Playwright's.
    browser_executable: str = ""


@dataclass(frozen=True)
class DownloaderConfig:
    num_chunks: int


@dataclass(frozen=True)
class ImapConfig:
    host: str
    port: int
    username: str
    password: str


@dataclass(frozen=True)
class IAConfig:
    s3_access_key: str
    s3_secret_key: str
    bucket_prefix: str
    collection: str
    common_description: str
    use_proxy: bool
    # Upload connections to the Internet Archive at once (each runs at about
    # 1 MB/s, so this caps the total upload speed), and how many of them one
    # large file may use for its parts.
    max_connections: int = 32
    connections_per_file: int = 8


@dataclass(frozen=True)
class AwsS3Config:
    linux_json_path: str
    windows_json_path: str


@dataclass(frozen=True)
class AppConfig:
    global_: GlobalConfig
    nvidia_portal: NvidiaPortalConfig
    downloader: DownloaderConfig
    imap: ImapConfig
    ia: IAConfig
    aws_s3: AwsS3Config


def _section(config: dict[str, Any], name: str) -> dict[str, Any]:
    section = config[name]
    if not isinstance(section, dict):
        raise TypeError(f"Config section '{name}' must be a mapping.")
    return section


@lru_cache
def load_config(path: str | PathLike[str] | None = None) -> AppConfig:
    config_path = path if path is not None else proj_path("config/config.yaml")
    with open(config_path, "r") as f:
        raw = yaml.safe_load(f)

    if not isinstance(raw, dict):
        raise TypeError("Config root must be a mapping.")

    global_config = _section(raw, "global")
    nvidia_portal_config = _section(raw, "nvidia_portal")
    downloader_config = _section(raw, "downloader")
    imap_config = _section(raw, "imap")
    ia_config = _section(raw, "ia")
    aws_s3_config = _section(raw, "aws_s3")

    return AppConfig(
        global_=GlobalConfig(
            download_dir=global_config["download_dir"],
            https_proxy=global_config["https_proxy"],
            num_workers=global_config["num_workers"],
        ),
        nvidia_portal=NvidiaPortalConfig(
            nvidia_username=nvidia_portal_config["nvidia_username"],
            nvidia_password=nvidia_portal_config["nvidia_password"],
            browser_executable=nvidia_portal_config.get("browser_executable") or "",
        ),
        downloader=DownloaderConfig(num_chunks=downloader_config["num_chunks"]),
        imap=ImapConfig(
            host=imap_config["host"],
            port=imap_config["port"],
            username=imap_config["username"],
            password=imap_config["password"],
        ),
        ia=IAConfig(
            s3_access_key=ia_config["s3_access_key"],
            s3_secret_key=ia_config["s3_secret_key"],
            bucket_prefix=ia_config["bucket_prefix"],
            collection=ia_config["collection"],
            common_description=ia_config["common_description"],
            use_proxy=ia_config["use_proxy"],
            max_connections=ia_config.get("max_connections", 32),
            connections_per_file=ia_config.get("connections_per_file", 8),
        ),
        aws_s3=AwsS3Config(
            linux_json_path=aws_s3_config["linux_json_path"],
            windows_json_path=aws_s3_config["windows_json_path"],
        ),
    )
