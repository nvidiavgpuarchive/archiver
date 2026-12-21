"""
Database models and every query the program runs (Pony ORM on SQLite).

    DriverMeta    one downloadable file as a source lists it
    FileChecksum  checksums of a downloaded file; identical files share a row
    ArchiveEntry  the Internet Archive item holding a DriverMeta's file, and
                  how far its upload and verification have got

Call init_db() once before using anything else here.

Pony rules followed in this module: keep db_session blocks short and never
await inside one. The functions are synchronous; async code calls them with
asyncio.to_thread.
"""

import json
import os
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from itertools import chain
from typing import Any

from pony import orm

import paths
from domain import S3_GAMING_TYPE, SOURCE_AWS_S3, SOURCE_NVIDIA, MetaInfo
from errors import ArchiverError
from logger import get_logger
from utils.files import proj_path
from utils.formatting import drop_empty_values

_logger = get_logger(__name__)


class VerificationState(str, Enum):
    PENDING = "PENDING"  # a worker is downloading or uploading it
    NOT_VERIFIED = "NOT_VERIFIED"  # uploaded, not yet checked on the Internet Archive
    COMPLETE = "COMPLETE"  # uploaded and checked
    INCOMPLETE = "INCOMPLETE"  # failed, or the check found it broken; will be retried


db = orm.Database()


class DriverMeta(db.Entity):
    id = orm.PrimaryKey(int, auto=True)
    downloadId = orm.Required(str, unique=True, index=True)
    description = orm.Required(str)
    name = orm.Required(str)

    releaseDate = orm.Optional(date)
    version = orm.Optional(str)
    downloadType = orm.Optional(str)
    linkType = orm.Optional(str)
    platformName = orm.Optional(str)
    platformVersion = orm.Optional(str)
    productName = orm.Optional(str)
    category = orm.Optional(str)
    checksumFormat = orm.Optional(str)
    productFamilies = orm.Optional(orm.Json)
    extra = orm.Optional(orm.Json)  # dict[str, Any] | None

    archive = orm.Optional("ArchiveEntry", reverse="meta")

    @staticmethod
    def from_json(meta_info: dict[str, Any]) -> "DriverMeta":
        values = {
            k: meta_info.get(k) for k in _field_names(DriverMeta, ["id", "archive"])
        }
        if values["releaseDate"]:
            values["releaseDate"] = date.fromisoformat(values["releaseDate"])
        return DriverMeta(**drop_empty_values(values))

    def to_json(self) -> MetaInfo:
        data = {
            k: getattr(self, k)
            for k in _field_names(DriverMeta, ["id", "archive"])
            if getattr(self, k)
        }
        data["releaseDate"] = self.releaseDate.isoformat() if self.releaseDate else None
        return data


class FileChecksum(db.Entity):
    id = orm.PrimaryKey(int, auto=True)
    size = orm.Required(int, size=64)
    md5 = orm.Required(str)
    sha1 = orm.Required(str)
    sha256 = orm.Required(str)
    sha512 = orm.Required(str)
    blake2b = orm.Required(str)

    shake_128 = orm.Optional(str)
    shake_256 = orm.Optional(str)
    sha224 = orm.Optional(str)
    sha384 = orm.Optional(str)
    sha3_224 = orm.Optional(str)
    sha3_256 = orm.Optional(str)
    sha3_384 = orm.Optional(str)
    sha3_512 = orm.Optional(str)
    blake2s = orm.Optional(str)
    crc32 = orm.Optional(str)

    filenames = orm.Required(orm.Json)
    archives = orm.Set("ArchiveEntry", reverse="file")

    extra = orm.Optional(orm.Json)  # dict[str, Any] | None

    def to_json(self) -> dict[str, Any]:
        fields = _field_names(FileChecksum, ["id", "archives"])
        return {k: getattr(self, k) for k in fields if getattr(self, k)}

    @staticmethod
    def from_json(json_data: dict[str, Any]) -> "FileChecksum":
        """Fields missing from `json_data` are stored as empty strings."""
        fields = _field_names(FileChecksum, ["id", "archives"])
        return FileChecksum(**{k: json_data.get(k, "") for k in fields})


class ArchiveEntry(db.Entity):
    identifier = orm.PrimaryKey(str)  # the Internet Archive item name

    ia_meta = orm.Optional(
        orm.Json
    )  # item metadata as returned by the Internet Archive

    meta = orm.Required(DriverMeta, reverse="archive", unique=True)
    file = orm.Optional("FileChecksum", reverse="archives")

    verificationState = orm.Required(str, default=VerificationState.NOT_VERIFIED)
    lastAttemptAt = orm.Optional(datetime)

    def to_json(self) -> dict[str, Any]:
        return {
            "identifier": self.identifier,
            "ia_meta": self.ia_meta,
            "meta": self.meta.to_json(),
            "file": self.file.to_json(),
        }


def _field_names(entity: type, exclude: list[str]) -> list[str]:
    """The entity's declared attribute names in order, minus `exclude` (Pony's own `_pk_` etc. are skipped)."""
    return [
        k
        for k, v in entity.__dict__.items()
        if isinstance(v, orm.core.Attribute)
        and not k.startswith("_")
        and k not in exclude
    ]


def init_db(path: str | None = None) -> None:
    """Open (creating if needed) the SQLite database at `path`, default data/db.sqlite."""
    if path is None:
        paths.make_data_dir()
    db.bind(provider="sqlite", filename=path or proj_path(paths.DB), create_db=True)
    db.generate_mapping(create_tables=True)


def source_of(meta: DriverMeta) -> str:
    """Which source a driver came from: AWS S3 entries are marked in `extra`, the rest are NVIDIA's."""
    if meta.extra and meta.extra.get("type") == S3_GAMING_TYPE:
        return SOURCE_AWS_S3
    return SOURCE_NVIDIA


# Syncing with a source
##


@orm.db_session
def sync_meta_to_db(meta_list: list[MetaInfo], source: str) -> None:
    """Add drivers the source lists that the database doesn't have yet."""
    known_ids = set(orm.select(m.downloadId for m in DriverMeta))
    new_metas = {
        m["downloadId"]: m for m in meta_list if m["downloadId"] not in known_ids
    }
    for meta in new_metas.values():
        DriverMeta.from_json(meta)
    _logger.info(f"Synced {len(new_metas)} meta entries to database.")

    listed_ids = {meta["downloadId"] for meta in meta_list}
    no_longer_listed = [
        m
        for m in DriverMeta.select()
        if source_of(m) == source and m.downloadId not in listed_ids
    ]
    if no_longer_listed:
        _logger.warning(
            f"{len(no_longer_listed)} entries in the database are no longer listed by {source}."
        )


# Main loop: what to work on next
##


@orm.db_session
def mark_all_pending_incomplete() -> None:
    """At start-up, entries still PENDING were interrupted by the last shutdown."""
    pending = orm.select(
        a for a in ArchiveEntry if a.verificationState == VerificationState.PENDING
    )[:]
    for archive in pending:
        archive.verificationState = VerificationState.INCOMPLETE
    if pending:
        _logger.info(f"Marked {len(pending)} entries as incomplete.")


# `skip` arguments below are downloadIds left out (the blacklist).


@orm.db_session
def get_states_count(skip: Collection[str] = ()) -> dict[VerificationState, int]:
    skip = tuple(skip)
    counts = orm.select(
        (a.verificationState, orm.count(a))
        for a in ArchiveEntry
        if not skip or a.meta.downloadId not in skip
    )
    found = {VerificationState(state): count for state, count in counts}
    return {state: found.get(state, 0) for state in VerificationState}


@orm.db_session
def get_meta_count(skip: Collection[str] = ()) -> int:
    skip = tuple(skip)
    metas = DriverMeta.select()
    if skip:
        metas = metas.filter(lambda m: m.downloadId not in skip)
    return metas.count()


@orm.db_session
def download_ids_not_from(source: str) -> list[str]:
    """The downloadIds of every other source's drivers."""
    return [m.downloadId for m in DriverMeta.select() if source_of(m) != source]


@orm.db_session
def next_task(source: str, skip: Collection[str] = ()) -> MetaInfo | None:
    """
    The next driver from `source` to download, in this order of priority:
    drivers never attempted, then failed ones never retried, then the failed
    one retried longest ago.
    """
    failed = orm.select(
        a for a in ArchiveEntry if a.verificationState == VerificationState.INCOMPLETE
    )
    never_attempted = (m for m in DriverMeta.select() if not m.archive)
    failed_never_retried = (a.meta for a in failed if a.lastAttemptAt is None)
    failed_oldest_first = (a.meta for a in failed.order_by(lambda a: a.lastAttemptAt))

    for meta in chain(never_attempted, failed_never_retried, failed_oldest_first):
        if source_of(meta) == source and meta.downloadId not in skip:
            return meta.to_json()
    return None


# Worker: one download-and-upload attempt
##


@orm.db_session
def reserve_archive_entry(download_id: str, new_identifier: str) -> str:
    """
    Mark the driver's archive entry PENDING and return its identifier,
    creating the entry with `new_identifier` if the driver has none yet.
    """
    meta = DriverMeta.get(downloadId=download_id)
    if not meta:
        raise ArchiverError(f"Meta not found for downloadId '{download_id}'")

    archive = ArchiveEntry.get(meta=meta.id) or ArchiveEntry(
        identifier=new_identifier, meta=meta
    )
    archive.verificationState = VerificationState.PENDING
    archive.lastAttemptAt = datetime.now()
    return archive.identifier


@orm.db_session
def mark_uploaded(identifier: str, file_path: str, checksums: dict[str, str]) -> None:
    """Record the uploaded file's checksums and queue the entry for verification."""
    filename = os.path.basename(file_path)
    file_entry = FileChecksum.get(md5=checksums["md5"])
    if not file_entry:
        file_entry = FileChecksum(
            filenames=[filename], size=os.path.getsize(file_path), **checksums
        )
    elif filename not in file_entry.filenames:
        file_entry.filenames.append(filename)

    archive = ArchiveEntry.get(identifier=identifier)
    if not archive:
        raise ArchiverError(f"Archive entry '{identifier}' disappeared during upload")
    archive.file = file_entry
    archive.verificationState = VerificationState.NOT_VERIFIED
    archive.lastAttemptAt = None


@orm.db_session
def mark_incomplete(identifier: str) -> None:
    archive = ArchiveEntry.get(identifier=identifier)
    if archive:
        archive.verificationState = VerificationState.INCOMPLETE


# Verifier
##


@dataclass(frozen=True)
class UnverifiedArchive:
    identifier: str
    filename: str  # the main file's name in the item
    md5: str


@orm.db_session
def mark_fileless_entries_incomplete() -> list[str]:
    """
    Entries that claim to be uploaded but have no file recorded can't be
    verified; send them back to be retried. Returns their identifiers.
    """
    fileless = orm.select(
        a
        for a in ArchiveEntry
        if a.verificationState
        in [VerificationState.COMPLETE, VerificationState.NOT_VERIFIED]
        and not a.file
    )[:]
    for archive in fileless:
        archive.verificationState = VerificationState.INCOMPLETE
    return [a.identifier for a in fileless]


@orm.db_session
def unverified_archives(limit: int) -> list[UnverifiedArchive]:
    archives = orm.select(
        a for a in ArchiveEntry if a.verificationState == VerificationState.NOT_VERIFIED
    )[:limit]
    return [
        UnverifiedArchive(a.identifier, a.file.filenames[0], a.file.md5)
        for a in archives
    ]


@orm.db_session
def record_verification(identifier: str, ok: bool, ia_meta: dict[str, Any]) -> None:
    """Mark the entry COMPLETE (keeping the item's metadata) or INCOMPLETE."""
    archive = ArchiveEntry.get(identifier=identifier)
    if not archive:
        return
    if ok:
        archive.verificationState = VerificationState.COMPLETE
        archive.ia_meta = ia_meta
    else:
        archive.verificationState = VerificationState.INCOMPLETE


# JSON export and import (also how the schema is migrated)
##


@orm.db_session
def dump_completed_to_json() -> dict[str, dict[str, Any]]:
    """{identifier: {identifier, ia_meta, meta, file}} for every COMPLETE entry."""
    if not (
        DriverMeta.select().count()
        and FileChecksum.select().count()
        and ArchiveEntry.select().count()
    ):
        raise ArchiverError(
            "Database is empty, refusing to dump to json. Have you just created the database?"
        )
    completed = ArchiveEntry.select(verificationState=VerificationState.COMPLETE)[:]
    return drop_empty_values({a.identifier: a.to_json() for a in completed})


@orm.db_session
def load_from_json(json_path: str) -> None:
    """Fill an empty database from a dump_completed_to_json() file."""
    if (
        DriverMeta.select().count()
        or FileChecksum.select().count()
        or ArchiveEntry.select().count()
    ):
        raise ArchiverError("Database is not empty, refusing to load from json.")

    with open(json_path, "r") as f:
        entries = json.load(f)

    for identifier, entry in entries.items():
        file = FileChecksum.get(md5=entry["file"]["md5"]) or FileChecksum.from_json(
            entry["file"]
        )
        ArchiveEntry(
            identifier=identifier,
            meta=DriverMeta.from_json(entry["meta"]),
            file=file,
            ia_meta=entry["ia_meta"],
            verificationState=VerificationState.COMPLETE,
        )
        orm.commit()
        _logger.debug(f"Loaded '{identifier}' to db.")
    _logger.info(f"Loaded {len(entries)} entries from json.")
