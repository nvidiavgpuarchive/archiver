"""
Reads config/config.yaml (see config.example/config.yaml) and the
config/nvidia_blacklist.yaml next to it into typed, read-only settings, and
keeps them up to date while the program runs:

    config = LiveConfig.from_file()
    config.on_change(apply)          # async apply(new_settings)
    await config.watch(stop_event)   # reloads whenever either file is saved
    config.current.ia.collection     # always the latest settings

Only the settings in LIVE_SETTINGS change while running; a change to any
other is logged as taking effect after a restart (credentials, the download
directory, the proxy and the like are only read at start).
"""

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, fields, replace
from os import PathLike
from pathlib import Path
from typing import Any

import yaml
from watchfiles import awatch

import paths
from logger import get_logger
from utils.files import proj_path

_logger = get_logger("config")

BLACKLIST_FILENAME = os.path.basename(paths.NVIDIA_BLACKLIST)

# Settings applied as soon as the config file is saved, as "section.key".
LIVE_SETTINGS = {
    "global.num_workers",
    "downloader.num_chunks",
    "ia.bucket_prefix",
    "ia.collection",
    "ia.common_description",
    "ia.max_connections",
    "ia.connections_per_file",
    "ia.ignore_slowdowns",
    "nvidia_blacklist.download_ids",
}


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
    # IA answers 503 SlowDown when it's busy. The refused part is always
    # retried; unless this is set, a part refused several times in a row also
    # lowers max_connections for a while.
    ignore_slowdowns: bool = False


@dataclass(frozen=True)
class AwsS3Config:
    linux_json_path: str
    windows_json_path: str


@dataclass(frozen=True)
class BlacklistConfig:
    # NVIDIA drivers never to download, by the portal's downloadId.
    download_ids: frozenset[str] = frozenset()


@dataclass(frozen=True)
class AppConfig:
    global_: GlobalConfig
    nvidia_portal: NvidiaPortalConfig
    downloader: DownloaderConfig
    imap: ImapConfig
    ia: IAConfig
    aws_s3: AwsS3Config
    nvidia_blacklist: BlacklistConfig = BlacklistConfig()


def _section(config: dict[str, Any], name: str) -> dict[str, Any]:
    section = config[name]
    if not isinstance(section, dict):
        raise TypeError(f"Config section '{name}' must be a mapping.")
    return section


def _positive_int(section: dict[str, Any], key: str, default: int | None = None) -> int:
    value = section.get(key, default) if default is not None else section[key]
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(
            f"Config '{key}' must be a whole number of at least 1, not {value!r}."
        )
    return value


def load_blacklist(path: str | PathLike[str]) -> BlacklistConfig:
    """
    The blacklist file is a YAML list of entries with a downloadId (and
    whatever else helps people remember why, e.g. name and reason). A missing
    file blacklists nothing.
    """
    if not os.path.exists(path):
        return BlacklistConfig()
    with open(path, "r") as f:
        entries = yaml.safe_load(f) or []
    if not isinstance(entries, list):
        raise TypeError(f"{path} must be a list of entries.")
    download_ids = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("downloadId"), str):
            raise ValueError(f"Every entry in {path} needs a downloadId: {entry!r}")
        download_ids.append(entry["downloadId"])
    return BlacklistConfig(frozenset(download_ids))


def load_config(path: str | PathLike[str] | None = None) -> AppConfig:
    """Read config.yaml at `path` (default config/config.yaml) and the blacklist beside it."""
    config_path = path if path is not None else proj_path(paths.CONFIG)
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
            num_workers=_positive_int(global_config, "num_workers"),
        ),
        nvidia_portal=NvidiaPortalConfig(
            nvidia_username=nvidia_portal_config["nvidia_username"],
            nvidia_password=nvidia_portal_config["nvidia_password"],
            browser_executable=nvidia_portal_config.get("browser_executable") or "",
        ),
        downloader=DownloaderConfig(
            num_chunks=_positive_int(downloader_config, "num_chunks")
        ),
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
            max_connections=_positive_int(ia_config, "max_connections", 32),
            connections_per_file=_positive_int(ia_config, "connections_per_file", 8),
            ignore_slowdowns=bool(ia_config.get("ignore_slowdowns", False)),
        ),
        aws_s3=AwsS3Config(
            linux_json_path=aws_s3_config["linux_json_path"],
            windows_json_path=aws_s3_config["windows_json_path"],
        ),
        nvidia_blacklist=load_blacklist(
            os.path.join(os.path.dirname(config_path), BLACKLIST_FILENAME)
        ),
    )


ConfigListener = Callable[[AppConfig], Awaitable[None]]


class LiveConfig:
    """
    The current settings. Built from a file, watch() keeps them in step with
    it and calls the on_change() listeners after each change.
    """

    def __init__(self, config: AppConfig, path: str | PathLike[str] | None = None):
        self.current = config
        self.path = Path(path).resolve() if path is not None else None
        self._listeners: list[ConfigListener] = []

    @classmethod
    def from_file(cls, path: str | PathLike[str] | None = None) -> "LiveConfig":
        path = path if path is not None else proj_path(paths.CONFIG)
        return cls(load_config(path), path)

    def on_change(self, listener: ConfigListener) -> None:
        self._listeners.append(listener)

    async def watch(self, stop: asyncio.Event, debounce_ms: int = 1600) -> None:
        """
        Reload the settings each time config.yaml or the blacklist is saved,
        until `stop` is set.

        The directory is watched rather than the file, because many editors
        save by writing a new file and renaming it over the old one.
        """
        if self.path is None:
            return
        path = self.path
        names = {path.name, BLACKLIST_FILENAME}
        try:
            async for _ in awatch(
                path.parent,
                watch_filter=lambda _change, changed: Path(changed).name in names,
                stop_event=stop,
                debounce=debounce_ms,
                recursive=False,
            ):
                await self.reload()
        except Exception as e:  # the run goes on, with the settings it has
            _logger.exception(f"Stopped watching {path} for changes: {e}")

    async def reload(self) -> None:
        """Re-read the file and apply what changed in it (see LIVE_SETTINGS)."""
        assert self.path is not None
        try:
            new = await asyncio.to_thread(load_config, self.path)
        except Exception as e:  # e.g. saved half-way: keep the settings we have
            _logger.warning(f"Config not reloaded, it has a problem: {e!r}")
            return

        old = self.current
        old_values, new_values = _flatten(old), _flatten(new)
        changed = [key for key in new_values if new_values[key] != old_values[key]]
        for key in changed:
            if key not in LIVE_SETTINGS:
                _logger.warning(
                    f"Config '{key}' changed: takes effect after a restart."
                )
        live_changes = [key for key in changed if key in LIVE_SETTINGS]
        if not live_changes:
            return

        self.current = _with_live_settings(old, new)
        for key in live_changes:
            if key == "nvidia_blacklist.download_ids":
                added = new_values[key] - old_values[key]
                removed = old_values[key] - new_values[key]
                _logger.info(
                    f"Blacklist changed: {len(new_values[key])} drivers skipped "
                    f"(added {sorted(added)}, removed {sorted(removed)})"
                )
                continue
            _logger.info(
                f"Config '{key}' changed: {_shorten(old_values[key])} -> "
                f"{_shorten(new_values[key])}"
            )
        for listener in self._listeners:
            try:
                await listener(self.current)
            except Exception as e:
                _logger.exception(f"Applying the new config failed: {e}")


def _flatten(config: AppConfig) -> dict[str, Any]:
    """{"section.key": value} for every setting ("global_" is "global")."""
    return {
        f"{section.rstrip('_')}.{key}": value
        for section, settings in asdict(config).items()
        for key, value in settings.items()
    }


def _with_live_settings(old: AppConfig, new: AppConfig) -> AppConfig:
    """`old` with the LIVE_SETTINGS taken from `new`."""
    sections = {}
    for section in fields(AppConfig):
        name = section.name.rstrip("_")
        old_section = getattr(old, section.name)
        new_section = getattr(new, section.name)
        sections[section.name] = replace(
            old_section,
            **{
                f.name: getattr(new_section, f.name)
                for f in fields(old_section)
                if f"{name}.{f.name}" in LIVE_SETTINGS
            },
        )
    return AppConfig(**sections)


def _shorten(value: Any, limit: int = 60) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."
