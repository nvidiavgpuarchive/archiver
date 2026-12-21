"""Reading config/config.yaml and the NVIDIA blacklist, and reloading them while running."""

import asyncio
import shutil
from pathlib import Path

import pytest

from app_config import AppConfig, LiveConfig
from utils.files import proj_path


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    shutil.copy(proj_path("config.example/config.yaml"), path)
    return path


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


@pytest.mark.asyncio
async def test_reload_applies_live_settings_only(config_file: Path) -> None:
    live = LiveConfig.from_file(config_file)
    seen: list[AppConfig] = []

    async def listener(new: AppConfig) -> None:
        seen.append(new)

    live.on_change(listener)
    edit(config_file, "max_connections: 32", "max_connections: 12")
    edit(config_file, 'download_dir: "/tmp/testdir"', 'download_dir: "/elsewhere"')
    await live.reload()

    assert live.current.ia.max_connections == 12
    assert live.current.global_.download_dir == "/tmp/testdir"  # needs a restart
    assert seen == [live.current]


@pytest.mark.asyncio
async def test_reload_keeps_settings_when_the_file_is_broken(
    config_file: Path,
) -> None:
    live = LiveConfig.from_file(config_file)
    before = live.current

    edit(config_file, "max_connections: 32", "max_connections: [")
    await live.reload()
    edit(config_file, "max_connections: [", "max_connections: 0")
    await live.reload()

    assert live.current is before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replace_file", [False, True], ids=["in place", "renamed over"]
)
async def test_watch_reloads_when_the_file_is_saved(
    config_file: Path, replace_file: bool
) -> None:
    live = LiveConfig.from_file(config_file)
    changed = asyncio.Event()

    async def listener(new: AppConfig) -> None:
        changed.set()

    live.on_change(listener)
    stop = asyncio.Event()
    watch = asyncio.create_task(live.watch(stop, debounce_ms=100))
    await asyncio.sleep(0.5)  # let the watcher start

    text = config_file.read_text().replace("num_workers: 1", "num_workers: 3")
    if replace_file:  # how many editors save
        temporary = config_file.with_name("config.yaml.tmp")
        temporary.write_text(text)
        temporary.replace(config_file)
    else:
        config_file.write_text(text)

    await asyncio.wait_for(changed.wait(), timeout=10)
    assert live.current.global_.num_workers == 3

    stop.set()
    await asyncio.wait_for(watch, timeout=5)


BLACKLIST = """
- downloadId: aaaa
  name: Broken driver
  reason: 404
- downloadId: bbbb
"""


def test_blacklist_is_read_from_beside_the_config(config_file: Path) -> None:
    assert LiveConfig.from_file(config_file).current.nvidia_blacklist.download_ids == (
        frozenset()
    )  # no blacklist file: nothing skipped
    (config_file.parent / "nvidia_blacklist.yaml").write_text(BLACKLIST)
    config = LiveConfig.from_file(config_file).current
    assert config.nvidia_blacklist.download_ids == {"aaaa", "bbbb"}


def test_blacklist_entries_need_a_download_id(config_file: Path) -> None:
    from app_config import load_config

    (config_file.parent / "nvidia_blacklist.yaml").write_text("- name: no id\n")
    with pytest.raises(ValueError, match="downloadId"):
        load_config(config_file)


@pytest.mark.asyncio
async def test_saving_the_blacklist_applies_it(config_file: Path) -> None:
    live = LiveConfig.from_file(config_file)
    changed = asyncio.Event()

    async def listener(new: AppConfig) -> None:
        changed.set()

    live.on_change(listener)
    stop = asyncio.Event()
    watch = asyncio.create_task(live.watch(stop, debounce_ms=100))
    await asyncio.sleep(0.5)

    (config_file.parent / "nvidia_blacklist.yaml").write_text(BLACKLIST)
    await asyncio.wait_for(changed.wait(), timeout=10)
    assert live.current.nvidia_blacklist.download_ids == {"aaaa", "bbbb"}

    stop.set()
    await asyncio.wait_for(watch, timeout=5)
