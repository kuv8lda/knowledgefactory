"""Private SQLite snapshots and fenced reconstruction into a new directory."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from ..core.sqlite_store import SQLiteStore

_TABLES = ("queue", "cues", "mechanisms", "evidence_proofs", "operations", "daily_digests")
_MAX_DATABASE = 30_000_000_000


@dataclass(frozen=True)
class Snapshot:
    directory: Path
    sha256: str
    counts: dict[str, int]


def _hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _sync(path: Path) -> None:
    handle = os.open(path, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _validate(path: Path) -> dict[str, int]:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity check failed")
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("SQLite foreign key check failed")
        return {
            name: connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            for name in _TABLES
        }


def audio_directory(state: Path) -> Path:
    local = state / "audio"
    return local if local.exists() else state.parent / "audio"


def _media(connection: sqlite3.Connection) -> dict[str, str]:
    # The receipt can commit before delivery_jobs has its audio pointer.
    media: dict[str, str] = {}
    for key, digest in connection.execute(
        "SELECT issue_id,audio_sha FROM delivery_jobs WHERE audio_sha IS NOT NULL "
        "UNION SELECT substr(operation_key,1,64),json_extract(result_json,'$.sha256') "
        "FROM operations WHERE stage='tts' AND state='settled' "
        "AND json_extract(result_json,'$.sha256') IS NOT NULL"
    ):
        if not re.fullmatch("[0-9a-f]{64}", key) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("invalid audio identity")
        if media.setdefault(f"{key}.mp3", digest) != digest:
            raise ValueError("conflicting audio receipts")
    return media


def _copy_audio(database: Path, source: Path, destination: Path, *, restoring: bool) -> None:
    with SQLiteStore(database, read_only=True) as db:
        expected = _media(db.connection)
    if source.is_symlink():
        raise ValueError("invalid audio directory")
    if restoring and source.exists() and {p.name for p in source.iterdir()} != set(expected):
        raise ValueError("unexpected audio inventory")
    if restoring or expected:
        destination.mkdir(mode=0o700)
        for name, digest in expected.items():
            original = source / name
            if (
                original.is_symlink()
                or not original.is_file()
                or original.stat().st_mode & 0o077
                or not 0 < original.stat().st_size <= 5_000_000
            ):
                raise ValueError("missing or unsafe audio file")
            target = destination / name
            target.touch(mode=0o600, exist_ok=False)
            shutil.copyfile(original, target)
            if _hash(target) != digest:
                raise ValueError("audio checksum mismatch")
            _sync(target)
        _sync(destination)


def create_backup(source: Path, destination: Path, *, timeout_s: float = 30) -> Snapshot:
    """Export a private online snapshot and its referenced audio."""
    if destination.exists() or not source.is_file() or timeout_s <= 0:
        raise ValueError(
            "backup requires an existing SQLite source, new destination and positive deadline"
        )
    usage = shutil.disk_usage(destination.parent)
    if usage.used / usage.total >= 0.95:
        raise OSError("backup paused under disk pressure")
    deadline = time.monotonic() + timeout_s

    def progress(_state: int, _remaining: int, _total: int) -> None:
        if time.monotonic() > deadline:
            raise TimeoutError("SQLite online backup deadline exceeded")

    with tempfile.TemporaryDirectory(prefix="kf-backup-", dir=destination.parent) as temp:
        root = Path(temp)
        sqlite_file = root / "snapshot.sqlite3"
        sqlite_file.touch(mode=0o600)
        with (
            closing(
                sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
            ) as writer,
            closing(sqlite3.connect(sqlite_file, timeout=1)) as copy,
        ):
            writer.backup(copy, pages=128, progress=progress, sleep=0.05)
            copy.execute("PRAGMA journal_mode=DELETE")
        counts = _validate(sqlite_file)
        package = root / "archive"
        package.mkdir(mode=0o700)
        _copy_audio(sqlite_file, audio_directory(source.parent), package / "audio", restoring=False)
        archive = package / "queue.sqlite3.gz"
        with sqlite_file.open("rb") as raw, gzip.open(archive, "wb", compresslevel=4) as zip_out:
            shutil.copyfileobj(raw, zip_out, length=1_048_576)
        archive.chmod(0o600)
        digest = _hash(archive)
        manifest = package / "manifest.json"
        manifest.write_text(
            json.dumps({"format": 2, "sha256": digest, "counts": counts}, sort_keys=True)
        )
        manifest.chmod(0o600)
        for path in (archive, manifest, package):
            _sync(path)
        package.rename(destination)
        _sync(destination.parent)
    return Snapshot(destination, digest, counts)


def restore_backup(snapshot: Path, destination: Path) -> Snapshot:
    """Verify archive and data, then block new provider submissions on the restored copy."""
    if destination.exists():
        raise FileExistsError("restore requires a new directory")
    archive = snapshot / "queue.sqlite3.gz"
    manifest = json.loads((snapshot / "manifest.json").read_text())
    digest = _hash(archive)
    if manifest.get("format") not in (1, 2) or manifest.get("sha256") != digest:
        raise ValueError("backup checksum does not match")
    with tempfile.TemporaryDirectory(prefix="kf-restore-", dir=destination.parent) as temp:
        package = Path(temp) / "restored"
        package.mkdir(mode=0o700)
        restored = package / "queue.sqlite3"
        copied = 0
        with gzip.open(archive, "rb") as stream, restored.open("xb") as output:
            restored.chmod(0o600)
            for block in iter(lambda: stream.read(1_048_576), b""):
                copied += len(block)
                if copied > _MAX_DATABASE:
                    raise ValueError("backup exceeds the restore size bound")
                output.write(block)
        actual = _validate(restored)
        if manifest.get("counts") != actual:
            raise ValueError("restored table counts do not match the snapshot")
        with SQLiteStore(restored) as store, store.connection:
            store.connection.execute(
                "INSERT OR REPLACE INTO restore_fence VALUES (1,?)", (time.time(),)
            )
        if manifest["format"] == 2:
            _copy_audio(restored, snapshot / "audio", package / "audio", restoring=True)
        _sync(restored)
        _sync(package)
        package.rename(destination)
        _sync(destination.parent)
    return Snapshot(destination, digest, actual)


def send_private_snapshot(
    snapshot: Snapshot, encrypt: Callable[[Path, Path], None], send: Callable[[Path, str], None]
) -> None:
    """Pass only separately encrypted bytes to an explicitly configured private sender."""
    if (snapshot.directory / "audio").exists():
        raise ValueError("external media packaging has not been approved")
    archive = snapshot.directory / "queue.sqlite3.gz"
    if _hash(archive) != snapshot.sha256:
        raise ValueError("backup checksum changed")
    with tempfile.TemporaryDirectory(prefix="kf-encrypted-", dir=snapshot.directory.parent) as temp:
        encrypted = Path(temp) / "snapshot.age"
        encrypt(archive, encrypted)
        if not encrypted.is_file() or encrypted.is_symlink() or _hash(encrypted) == snapshot.sha256:
            raise ValueError("encrypted backup artifact was not produced")
        send(encrypted, _hash(encrypted))
