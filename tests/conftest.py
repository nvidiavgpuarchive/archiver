"""Shared fixtures: every test that touches the database gets a fresh, empty one."""

from collections.abc import Iterator

import pytest

import db


@pytest.fixture(scope="session")
def _database(tmp_path_factory: pytest.TempPathFactory) -> None:
    # Pony can bind a database only once per process, so bind it to a temp file once.
    db.init_db(str(tmp_path_factory.mktemp("db") / "test.sqlite"))


@pytest.fixture
def empty_db(_database: None) -> Iterator[None]:
    db.db.drop_all_tables(with_all_data=True)
    db.db.create_tables()
    yield


def make_meta(download_id: str, **fields: object) -> dict:
    """A MetaInfo with sensible defaults; override any field by keyword."""
    meta = {
        "downloadId": download_id,
        "description": f"Driver {download_id}",
        "name": f"driver-{download_id}.zip",
        "category": "Driver",
        "platformName": "Linux KVM",
        "platformVersion": "",
        "version": "17.1",
        "releaseDate": "2026-01-01",
        "productFamilies": ["vGPU"],
        "extra": {},
    }
    meta.update(fields)
    return meta


def s3_meta(download_id: str, **fields: object) -> dict:
    return make_meta(
        download_id,
        category="GamingDriver",
        extra={"type": "S3 Gaming", "content": {"Key": f"linux/{download_id}.run"}},
        **fields,
    )
