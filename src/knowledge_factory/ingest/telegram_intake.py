"""Bounded offline Telegram staging, separate from the existing YouTube queue.

Only explicitly authorized local text imports are accepted. Approval objects
must originate from the caller's independently verified source/rights registry.
They are not generated from the export and this module cannot authenticate the
operator's evidence. No network, external operations, publication or worker
scheduling occurs here.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Self

from ..core.source_identity import positive_provider_id, public_username, telegram_source
from .telegram_export import ImportedTelegramMessage, parse_public_channel_export

MAX_INTAKE_SOURCES = 50_000
MAX_INTAKE_MESSAGES = 50_000
MAX_INTAKE_REVISIONS = 100_000
MAX_TEXT_STORAGE_BYTES = 64 * 1024 * 1024
MAX_READY_PAGE = 1000
_APPLICATION_ID = 0x4B465447  # KFTG: independent from the existing queue schema.
_SCHEMA_VERSION = 2
_APPROVAL_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_TABLES_V1 = frozenset({"telegram_sources", "telegram_messages", "telegram_revisions"})
_TABLES = _TABLES_V1 | {"telegram_processing"}
_SCHEMA = (
    """
    CREATE TABLE telegram_sources (
        channel_id INTEGER PRIMARY KEY CHECK(channel_id > 0),
        alias TEXT NOT NULL,
        approval_ref TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE telegram_messages (
        channel_id INTEGER NOT NULL REFERENCES telegram_sources(channel_id),
        message_id INTEGER NOT NULL CHECK(message_id > 0),
        published_at INTEGER NOT NULL CHECK(published_at >= 0),
        state TEXT NOT NULL CHECK(state IN ('ready','conflict')),
        PRIMARY KEY(channel_id,message_id)
    )
    """,
    """
    CREATE TABLE telegram_revisions (
        channel_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        sha256 TEXT NOT NULL CHECK(length(sha256)=64),
        text TEXT NOT NULL,
        PRIMARY KEY(channel_id,message_id,sha256),
        FOREIGN KEY(channel_id,message_id)
            REFERENCES telegram_messages(channel_id,message_id)
    )
    """,
)

_SCHEMA_V2 = (
    "ALTER TABLE telegram_sources ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1 "
    "CHECK(enabled IN (0,1))",
    """
    CREATE TABLE telegram_processing (
        job_id TEXT PRIMARY KEY CHECK(length(job_id)=64),
        channel_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        revision_sha256 TEXT NOT NULL,
        version TEXT NOT NULL,
        approval_ref TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('leased','settled','blocked')),
        owner TEXT NOT NULL,
        token INTEGER NOT NULL CHECK(token >= 1),
        lease_until REAL,
        request_sha256 TEXT CHECK(length(request_sha256)=64),
        receipt_sha256 TEXT UNIQUE CHECK(length(receipt_sha256)=64),
        outcome_json TEXT,
        UNIQUE(channel_id,message_id,revision_sha256,version),
        FOREIGN KEY(channel_id,message_id,revision_sha256)
            REFERENCES telegram_revisions(channel_id,message_id,sha256),
        CHECK(
            (state='leased' AND lease_until IS NOT NULL AND request_sha256 IS NULL
                AND receipt_sha256 IS NULL AND outcome_json IS NULL) OR
            (state='settled' AND lease_until IS NULL AND request_sha256 IS NOT NULL
                AND receipt_sha256 IS NOT NULL AND outcome_json IS NOT NULL) OR
            (state='blocked' AND lease_until IS NULL AND request_sha256 IS NULL
                AND receipt_sha256 IS NULL AND outcome_json IS NULL)
        )
    )
    """,
)


@dataclass(frozen=True)
class ApprovedTelegramSource:
    channel_id: int
    verified_public_username: str
    approval_ref: str  # Non-secret identifier of the external approval record.
    allow_offline_text: bool


@dataclass(frozen=True)
class IntakeReceipt:
    new_messages: int
    new_revisions: int
    duplicates: int
    new_conflicts: int


@dataclass(frozen=True)
class IntakeStatus:
    ready: int
    conflicted: int
    revisions: int


def _identity_fields(value: ApprovedTelegramSource) -> tuple[int, str, str]:
    if not isinstance(value, ApprovedTelegramSource):
        raise ValueError("explicit Telegram source record required")
    channel_id = positive_provider_id(value.channel_id)
    alias = public_username(value.verified_public_username)
    if (
        not isinstance(value.approval_ref, str)
        or _APPROVAL_REF.fullmatch(value.approval_ref) is None
    ):
        raise ValueError("invalid non-secret Telegram approval reference")
    return channel_id, alias, value.approval_ref


def _approved(value: ApprovedTelegramSource) -> tuple[int, str, str]:
    if not isinstance(value, ApprovedTelegramSource) or value.allow_offline_text is not True:
        raise ValueError("explicit offline Telegram text approval required")
    return _identity_fields(value)


def _read_cursor(value: int) -> int:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError("invalid Telegram message cursor")
    return value


def _ready_record(row: sqlite3.Row, channel: int, alias: str) -> ImportedTelegramMessage:
    text = row["text"]
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != row["sha256"]:
        raise ValueError("stored text revision hash mismatch")
    return ImportedTelegramMessage(
        identity=telegram_source(channel, row["message_id"], alias),
        published_at=datetime.fromtimestamp(row["published_at"], tz=UTC),
        text=text,
        revision_sha256=row["sha256"],
    )


def _private_file(path: Path) -> None:
    parent = path.parent
    if parent.is_symlink() or not parent.is_dir():
        raise ValueError("expected private intake directory")
    info = parent.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("expected private intake directory")
    # Exclusive creation will not follow a symlink or change an existing file.
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    info = path.lstat()
    # SQLite sidecar journals are named by path, so hard-link aliases are unsafe.
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or info.st_nlink != 1
    ):
        raise ValueError("expected private regular file for Telegram intake")


class TelegramIntakeStore:
    """Explicit local sidecar; no migration or writes to the existing video queue."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._connection: sqlite3.Connection | None = None

    @property
    def _db(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("Telegram intake must be opened first")
        return self._connection

    def __enter__(self) -> Self:
        if self._connection is not None:
            raise RuntimeError("Telegram intake is already open")
        _private_file(self.path)
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=FULL")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                marker = conn.execute("PRAGMA application_id").fetchone()[0]
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                tables = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"
                    )
                }
                if marker == version == 0 and not tables:
                    for statement in (*_SCHEMA, *_SCHEMA_V2):
                        conn.execute(statement)
                    conn.execute(f"PRAGMA application_id={_APPLICATION_ID}")
                    conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
                elif marker == _APPLICATION_ID and version == 1 and tables == _TABLES_V1:
                    for statement in _SCHEMA_V2:
                        conn.execute(statement)
                    conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
                elif marker != _APPLICATION_ID or version != _SCHEMA_VERSION or tables != _TABLES:
                    raise ValueError("unsupported Telegram intake database")
                if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                    raise ValueError("Telegram intake foreign keys unavailable")
            self._connection = conn
        except BaseException:
            conn.close()
            raise
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._db.close()
        self._connection = None

    def _known_source(self, authority: tuple[int, str, str]) -> bool:
        channel, alias, ref = authority
        saved = self._db.execute(
            "SELECT alias,approval_ref,enabled FROM telegram_sources WHERE channel_id=?",
            (channel,),
        ).fetchone()
        if saved is None:
            return False
        if (saved["alias"], saved["approval_ref"]) != (alias, ref):
            # Alias/approval changes need a separately reviewed remapping policy.
            raise ValueError("Telegram intake approval does not match stored source")
        if saved["enabled"] != 1:
            raise ValueError("Telegram intake source is fenced")
        return True

    def _insert_source(self, authority: tuple[int, str, str], *, enabled: bool) -> None:
        count = self._db.execute("SELECT COUNT(*) FROM telegram_sources").fetchone()[0]
        if count >= MAX_INTAKE_SOURCES:
            raise ValueError("Telegram intake capacity exceeded")
        self._db.execute(
            "INSERT INTO telegram_sources(channel_id,alias,approval_ref,enabled) VALUES (?,?,?,?)",
            (*authority, int(enabled)),
        )

    def fence_source(self, *, revoked: ApprovedTelegramSource) -> None:
        """Persist the operator's explicit revocation; no implicit re-enable or deletion."""
        if (
            not isinstance(revoked, ApprovedTelegramSource)
            or revoked.allow_offline_text is not False
        ):
            raise ValueError("explicit revoked Telegram approval record required")
        channel, alias, ref = _identity_fields(revoked)
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT alias,approval_ref FROM telegram_sources WHERE channel_id=?", (channel,)
            ).fetchone()
            if row is None:
                # A revocation issued before the first import must still deny a stale approval.
                self._insert_source((channel, alias, ref), enabled=False)
                return
            if tuple(row) != (alias, ref):
                raise ValueError("Telegram intake revocation does not match stored source")
            self._db.execute("UPDATE telegram_sources SET enabled=0 WHERE channel_id=?", (channel,))
            self._db.execute(
                "UPDATE telegram_processing SET state='blocked',lease_until=NULL "
                "WHERE channel_id=? AND state='leased'",
                (channel,),
            )

    def _capacity(self) -> tuple[int, int, int]:
        messages = self._db.execute("SELECT COUNT(*) FROM telegram_messages").fetchone()[0]
        row = self._db.execute(
            "SELECT COUNT(*),coalesce(sum(length(CAST(text AS BLOB))),0) FROM telegram_revisions"
        ).fetchone()
        return int(messages), int(row[0]), int(row[1])

    def import_public_export(
        self, raw: bytes, *, approval: ApprovedTelegramSource
    ) -> IntakeReceipt:
        authority = _approved(approval)
        channel, alias, _ = authority
        records = parse_public_channel_export(
            raw, verified_channel_id=channel, verified_public_username=alias
        )
        new_messages = new_revisions = duplicates = new_conflicts = 0
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            known = self._known_source(authority)
            if not known and records:
                self._insert_source(authority, enabled=True)
            messages, revisions, text_bytes = self._capacity()
            for record in records:
                message_id = int(record.identity.provider_id.split(":")[1])
                published_at = int(record.published_at.timestamp())
                saved = self._db.execute(
                    "SELECT published_at,state FROM telegram_messages "
                    "WHERE channel_id=? AND message_id=?",
                    (channel, message_id),
                ).fetchone()
                if saved is not None and saved["published_at"] != published_at:
                    raise ValueError("conflicting Telegram publication timestamp")
                existing = self._db.execute(
                    "SELECT text FROM telegram_revisions WHERE channel_id=? AND message_id=? "
                    "AND sha256=?",
                    (channel, message_id, record.revision_sha256),
                ).fetchone()
                if existing is not None:
                    if existing[0] != record.text:
                        raise ValueError("stored Telegram text revision collision or corruption")
                    duplicates += 1
                    continue
                size = len(record.text.encode("utf-8"))
                if (
                    messages + int(saved is None) > MAX_INTAKE_MESSAGES
                    or revisions + 1 > MAX_INTAKE_REVISIONS
                    or text_bytes + size > MAX_TEXT_STORAGE_BYTES
                ):
                    raise ValueError("Telegram intake capacity exceeded")
                if saved is None:
                    self._db.execute(
                        "INSERT INTO telegram_messages VALUES (?,?,?,'ready')",
                        (channel, message_id, published_at),
                    )
                    new_messages += 1
                    messages += 1
                elif saved["state"] == "ready":
                    # No edit chronology is inferred from import order.
                    self._db.execute(
                        "UPDATE telegram_messages SET state='conflict' "
                        "WHERE channel_id=? AND message_id=?",
                        (channel, message_id),
                    )
                    self._db.execute(
                        "UPDATE telegram_processing SET state='blocked',lease_until=NULL "
                        "WHERE channel_id=? AND message_id=? AND state='leased'",
                        (channel, message_id),
                    )
                    new_conflicts += 1
                self._db.execute(
                    "INSERT INTO telegram_revisions VALUES (?,?,?,?)",
                    (channel, message_id, record.revision_sha256, record.text),
                )
                new_revisions += 1
                revisions += 1
                text_bytes += size
        return IntakeReceipt(new_messages, new_revisions, duplicates, new_conflicts)

    def status(self, *, approval: ApprovedTelegramSource) -> IntakeStatus:
        authority = _approved(approval)
        with self._db:
            self._db.execute("BEGIN")
            if not self._known_source(authority):
                return IntakeStatus(0, 0, 0)
            row = self._db.execute(
                "SELECT coalesce(sum(state='ready'),0),coalesce(sum(state='conflict'),0) "
                "FROM telegram_messages WHERE channel_id=?",
                (authority[0],),
            ).fetchone()
            revisions = self._db.execute(
                "SELECT COUNT(*) FROM telegram_revisions WHERE channel_id=?", (authority[0],)
            ).fetchone()[0]
            return IntakeStatus(int(row[0]), int(row[1]), int(revisions))

    def ready_sources(
        self, *, approval: ApprovedTelegramSource, limit: int = 100, after_message_id: int = 0
    ) -> tuple[ImportedTelegramMessage, ...]:
        """Bounded, non-consuming read ordered by message ID.

        The exclusive cursor is scoped to the approved channel. Each page is
        a fresh snapshot; restart from zero to include newly imported older IDs.
        This is not an external processing or delivery lease.
        """
        authority = _approved(approval)
        if type(limit) is not int or not 1 <= limit <= MAX_READY_PAGE:
            raise ValueError("Telegram intake read limit exceeded")
        cursor = _read_cursor(after_message_id)
        with self._db:
            self._db.execute("BEGIN")
            if not self._known_source(authority):
                return ()
            channel, alias, _ = authority
            records = []
            for row in self._db.execute(
                "SELECT m.message_id,m.published_at,r.sha256,r.text FROM telegram_messages m "
                "JOIN telegram_revisions r USING(channel_id,message_id) "
                "WHERE m.channel_id=? AND m.message_id>? AND m.state='ready' AND "
                "(SELECT COUNT(*) FROM telegram_revisions x "
                " WHERE x.channel_id=m.channel_id AND x.message_id=m.message_id)=1 "
                "ORDER BY m.message_id LIMIT ?",
                (channel, cursor, limit),
            ):
                records.append(_ready_record(row, channel, alias))
            return tuple(records)
