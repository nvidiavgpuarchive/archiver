import json
from datetime import datetime

import pytest
from conftest import make_meta, s3_meta
from pony import orm

import db
from db import ArchiveEntry, DriverMeta, VerificationState
from domain import SOURCE_AWS_S3, SOURCE_NVIDIA
from errors import ArchiverError

CHECKSUMS = {
    "md5": "m",
    "sha1": "s1",
    "sha256": "s256",
    "sha512": "s512",
    "blake2b": "b2",
}


def archive(
    download_id: str, state: VerificationState, last_attempt: datetime | None
) -> None:
    with orm.db_session:
        ArchiveEntry(
            identifier=f"item_{download_id}",
            meta=DriverMeta.get(downloadId=download_id),
            verificationState=state,
            lastAttemptAt=last_attempt,
        )


def test_meta_round_trip(empty_db: None) -> None:
    meta = make_meta("a")
    with orm.db_session:
        stored = DriverMeta.from_json(meta).to_json()
    assert stored["downloadId"] == "a"
    assert stored["releaseDate"] == "2026-01-01"
    assert stored["productFamilies"] == ["vGPU"]
    assert "platformVersion" not in stored  # empty values are dropped


def test_meta_without_release_date(empty_db: None) -> None:
    meta = make_meta("a")
    del meta["releaseDate"]
    with orm.db_session:
        assert DriverMeta.from_json(meta).to_json()["releaseDate"] is None


def test_sync_adds_only_new_entries(empty_db: None) -> None:
    db.sync_meta_to_db([make_meta("a"), make_meta("b")], SOURCE_NVIDIA)
    db.sync_meta_to_db([make_meta("b"), make_meta("c"), make_meta("c")], SOURCE_NVIDIA)
    assert db.get_meta_count() == 3


def test_next_task_priority_and_source(empty_db: None) -> None:
    db.sync_meta_to_db(
        [
            make_meta(i)
            for i in ["done", "retried_old", "retried_new", "never_retried", "new"]
        ]
        + [s3_meta("gaming")],
        SOURCE_NVIDIA,
    )
    archive("done", VerificationState.COMPLETE, None)
    archive("retried_new", VerificationState.INCOMPLETE, datetime(2026, 6, 2))
    archive("retried_old", VerificationState.INCOMPLETE, datetime(2026, 6, 1))
    archive("never_retried", VerificationState.INCOMPLETE, None)

    def take_next(source: str) -> str | None:
        meta = db.next_task(source)
        if meta:  # pretend a worker picked it up
            db.reserve_archive_entry(meta["downloadId"], f"item_{meta['downloadId']}")
        return meta and meta["downloadId"]

    assert take_next(SOURCE_NVIDIA) == "new"
    assert take_next(SOURCE_NVIDIA) == "never_retried"
    assert take_next(SOURCE_NVIDIA) == "retried_old"
    assert take_next(SOURCE_NVIDIA) == "retried_new"
    assert take_next(SOURCE_NVIDIA) is None
    assert take_next(SOURCE_AWS_S3) == "gaming"


def test_blacklisted_drivers_are_skipped_and_not_counted(empty_db: None) -> None:
    db.sync_meta_to_db([make_meta(i) for i in ["done", "broken", "new"]], SOURCE_NVIDIA)
    archive("done", VerificationState.COMPLETE, None)
    archive("broken", VerificationState.INCOMPLETE, None)
    skip = frozenset({"broken"})

    assert db.next_task(SOURCE_NVIDIA, skip)["downloadId"] == "new"
    assert db.get_meta_count(skip) == 2
    assert db.get_states_count(skip)[VerificationState.INCOMPLETE] == 0
    assert db.get_states_count()[VerificationState.INCOMPLETE] == 1

    db.reserve_archive_entry("new", "item_new")
    assert db.next_task(SOURCE_NVIDIA, skip) is None


def test_upload_then_verify(empty_db: None, tmp_path: pytest.TempPathFactory) -> None:
    db.sync_meta_to_db([make_meta("a")], SOURCE_NVIDIA)
    identifier = db.reserve_archive_entry("a", "item_a")
    assert db.get_states_count()[VerificationState.PENDING] == 1

    path = tmp_path / "driver-a.zip"
    path.write_bytes(b"12345")
    db.mark_uploaded(identifier, str(path), CHECKSUMS)
    assert db.unverified_archives(10) == [
        db.UnverifiedArchive("item_a", "driver-a.zip", "m")
    ]

    db.record_verification(identifier, ok=True, ia_meta={"title": "x"})
    assert db.get_states_count()[VerificationState.COMPLETE] == 1


def test_reserve_reuses_existing_identifier(empty_db: None) -> None:
    db.sync_meta_to_db([make_meta("a")], SOURCE_NVIDIA)
    assert db.reserve_archive_entry("a", "first") == "first"
    assert db.reserve_archive_entry("a", "second") == "first"


def test_dump_load_dump_is_identical(
    empty_db: None, tmp_path: pytest.TempPathFactory
) -> None:
    db.sync_meta_to_db([make_meta("a"), s3_meta("b")], SOURCE_NVIDIA)
    for download_id in ["a", "b"]:
        identifier = db.reserve_archive_entry(download_id, f"item_{download_id}")
        path = tmp_path / f"{download_id}.zip"
        path.write_bytes(download_id.encode())
        db.mark_uploaded(identifier, str(path), CHECKSUMS | {"md5": download_id})
        db.record_verification(identifier, ok=True, ia_meta={"title": download_id})
    first_dump = db.dump_completed_to_json()

    dump_path = tmp_path / "dump.json"
    dump_path.write_text(json.dumps(first_dump))
    db.db.drop_all_tables(with_all_data=True)
    db.db.create_tables()
    db.load_from_json(str(dump_path))

    assert db.dump_completed_to_json() == first_dump


def test_load_refuses_non_empty_database(
    empty_db: None, tmp_path: pytest.TempPathFactory
) -> None:
    db.sync_meta_to_db([make_meta("a")], SOURCE_NVIDIA)
    path = tmp_path / "dump.json"
    path.write_text("{}")
    with pytest.raises(ArchiverError):
        db.load_from_json(str(path))
