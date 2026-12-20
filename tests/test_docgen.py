import os

import pytest
from conftest import make_meta, s3_meta

import db
import docgen
from docgen import DocGen
from domain import SOURCE_NVIDIA

ORDER = ["category", "platformName", "version"]


def entries(*metas: dict) -> dict:
    return {
        f"id{i}": {
            "identifier": f"id{i}",
            "meta": meta,
            "file": {"md5": str(i), "size": 1},
        }
        for i, meta in enumerate(metas)
    }


def meta(platform: str, version: str, date: str = "2026-01-01") -> dict:
    return {
        "category": "Driver",
        "platformName": platform,
        "version": version,
        "description": f"{platform} {version}",
        "releaseDate": date,
    }


def test_small_category_is_still_split_for_the_readme() -> None:
    data = entries(meta("Linux", "17.1"), meta("Windows", "17.1"))
    tree = docgen._partition(data, list(data), ORDER)
    assert tree == {"Driver": {"Linux": ["id0"], "Windows": ["id1"]}}


def test_single_entry_category() -> None:
    data = entries(meta("Linux", "17.1"))
    assert docgen._partition(data, list(data), ORDER) == {"Driver": {"Linux": ["id0"]}}


def test_large_groups_are_split_further() -> None:
    data = entries(
        *(meta("Linux", f"17.{i}") for i in range(20)), meta("Windows", "16.0")
    )
    tree = docgen._partition(data, list(data), ORDER)
    assert list(tree["Driver"]) == ["Linux", "Windows"]
    assert tree["Driver"]["Windows"] == ["id20"]


def test_versions_sort_numerically_newest_first() -> None:
    versions = ["17.9", "17.10", "16.12", "17.1"]
    assert sorted(versions, key=docgen._sort_key, reverse=True) == [
        "17.10",
        "17.9",
        "17.1",
        "16.12",
    ]


def test_newest_entry_uses_release_date() -> None:
    data = entries(
        meta("Linux", "17.1", "2026-01-01"), meta("Linux", "16.0", "2026-03-01")
    )
    assert docgen._newest_entry(list(data), data, ORDER)["entry"]["identifier"] == "id1"
    assert docgen._newest_entry([], data, ORDER) is None


def test_breadcrumbs_label_bare_numbers() -> None:
    crumbs = docgen._breadcrumbs(["Driver", "Linux", "17.1"], ORDER)
    assert [c["name"] for c in crumbs] == ["Driver", "Linux", "version : 17.1"]
    assert crumbs[0]["url"] == "/README.md"


def test_refuses_foreign_non_empty_folder(tmp_path: pytest.TempPathFactory) -> None:
    (tmp_path / "something.txt").write_text("not ours")
    with pytest.raises(docgen.ArchiverError):
        DocGen(str(tmp_path))


def test_generate_small_site(empty_db: None, tmp_path: pytest.TempPathFactory) -> None:
    # Two drivers and one gaming driver: far below the split threshold.
    db.sync_meta_to_db(
        [make_meta("a"), make_meta("b", platformName="Windows"), s3_meta("c")],
        SOURCE_NVIDIA,
    )
    for download_id in "abc":
        identifier = db.reserve_archive_entry(download_id, f"item_{download_id}")
        path = tmp_path / f"{download_id}.zip"
        path.write_bytes(download_id.encode())
        checksums = {
            "md5": download_id,
            "sha1": "x",
            "sha256": "x",
            "sha512": "x",
            "blake2b": "x",
        }
        db.mark_uploaded(identifier, str(path), checksums)
        db.record_verification(identifier, ok=True, ia_meta={"title": download_id})

    site = tmp_path / "site"
    DocGen(str(site)).generate()

    readme = (site / "README.md").read_text()
    assert "static/Driver Counts/2/blue" in readme
    assert "static/Cloud Gaming Driver Count/1/purple" in readme
    assert "static/Non-Driver Count/0/black" in readme
    assert len(os.listdir(site / "details")) == 3
    assert not (site / "index" / ".md").exists()
    assert (site / "index" / "Driver.md").exists()
