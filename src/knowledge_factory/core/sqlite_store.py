"""Durable SQLite queue foundation with fenced leases scoped to one step."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Self, cast

from .batch import BATCH_SCHEMA
from .operations import OPERATIONS_SCHEMA

_SCHEMA = """
CREATE TABLE queue (
    video_id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    source_channel TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','fetched','quick_done','fetched_full','extracted','done','failed')),
    retries INTEGER NOT NULL DEFAULT 0 CHECK(retries >= 0),
    next_attempt_at REAL NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_token INTEGER NOT NULL DEFAULT 0 CHECK(lease_token >= 0),
    lease_until REAL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    last_error TEXT,
    external_state TEXT NOT NULL DEFAULT 'none'
        CHECK(external_state IN ('none','prepared','submitted','in_progress','unknown','succeeded','failed')),
    external_request_key TEXT UNIQUE,
    batch_id TEXT,
    CHECK((lease_owner IS NULL AND lease_until IS NULL)
       OR (lease_owner IS NOT NULL AND lease_until IS NOT NULL))
);
CREATE INDEX queue_eligible ON queue(status, next_attempt_at, lease_until);
CREATE TABLE channel_watermarks (
    channel TEXT PRIMARY KEY,
    source_fingerprint TEXT NOT NULL,
    cursor TEXT,
    last_scan_at REAL,
    last_complete_at REAL
);
CREATE TABLE cues (
    video_id TEXT NOT NULL REFERENCES queue(video_id),
    transcript_sha256 TEXT NOT NULL,
    cue_index INTEGER NOT NULL CHECK(cue_index >= 0),
    start_sec REAL NOT NULL CHECK(start_sec >= 0),
    end_sec REAL NOT NULL CHECK(end_sec > start_sec),
    text TEXT NOT NULL,
    PRIMARY KEY(video_id, transcript_sha256, cue_index)
);
CREATE TABLE mechanisms (
    id TEXT PRIMARY KEY,
    statement TEXT NOT NULL,
    extractor_version TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE evidence (
    mechanism_id TEXT NOT NULL REFERENCES mechanisms(id),
    video_id TEXT NOT NULL,
    transcript_sha256 TEXT NOT NULL,
    cue_index INTEGER NOT NULL,
    quote TEXT NOT NULL,
    verification_status TEXT NOT NULL DEFAULT 'unverified'
        CHECK(verification_status IN ('unverified','verified','verified_fuzzy')),
    PRIMARY KEY(mechanism_id, video_id, transcript_sha256, cue_index, quote),
    FOREIGN KEY(video_id, transcript_sha256, cue_index)
        REFERENCES cues(video_id, transcript_sha256, cue_index)
);
"""
_SCHEMA_V2 = (
    "ALTER TABLE queue ADD COLUMN skip_reason TEXT CHECK(skip_reason = 'no_subs')",
    """
    CREATE TABLE transcripts (
        video_id TEXT NOT NULL REFERENCES queue(video_id),
        transcript_sha256 TEXT NOT NULL,
        format TEXT,
        raw_subtitles TEXT NOT NULL,
        PRIMARY KEY(video_id, transcript_sha256)
    )
    """,
    """
    INSERT INTO transcripts(video_id, transcript_sha256, format, raw_subtitles)
    SELECT video_id, payload_json ->> '$.transcript_sha256',
           payload_json ->> '$.subtitle_format', payload_json ->> '$.raw_subtitles'
    FROM queue WHERE json_type(payload_json, '$.transcript_sha256') = 'text'
                AND json_type(payload_json, '$.raw_subtitles') = 'text'
    """,
    """
    UPDATE queue SET skip_reason='no_subs'
    WHERE status='fetched' AND payload_json ->> '$.transcript_status' = 'no_subs'
      AND NOT EXISTS (SELECT 1 FROM cues WHERE cues.video_id=queue.video_id)
    """,
)
_SCHEMA_V4 = (
    """
    CREATE TABLE waves (
        wave_id TEXT PRIMARY KEY,
        rules_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE wave_candidates (
        wave_id TEXT NOT NULL REFERENCES waves(wave_id),
        text_sha256 TEXT NOT NULL,
        video_id TEXT NOT NULL REFERENCES queue(video_id),
        domain TEXT NOT NULL,
        relevance INTEGER NOT NULL,
        rank INTEGER NOT NULL,
        reason TEXT NOT NULL,
        selected INTEGER NOT NULL CHECK(selected IN (0,1)),
        PRIMARY KEY(wave_id, text_sha256),
        UNIQUE(wave_id, rank)
    )
    """,
    "CREATE INDEX selected_wave_text ON wave_candidates(text_sha256) WHERE selected=1",
)
_SCHEMA_V5 = (
    """
    CREATE TABLE document_embeddings (
        text_sha256 TEXT NOT NULL,
        model TEXT NOT NULL,
        dimensions INTEGER NOT NULL,
        version TEXT NOT NULL,
        vector BLOB NOT NULL CHECK(length(vector) = 4*dimensions),
        PRIMARY KEY(text_sha256, model, dimensions, version)
    )
    """,
    """
    CREATE TABLE cluster_runs (
        run_id TEXT PRIMARY KEY,
        wave_id TEXT NOT NULL REFERENCES waves(wave_id),
        model TEXT NOT NULL,
        dimensions INTEGER NOT NULL,
        embedding_version TEXT NOT NULL,
        cluster_version TEXT NOT NULL,
        minimum_size INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE cluster_members (
        run_id TEXT NOT NULL REFERENCES cluster_runs(run_id),
        video_id TEXT NOT NULL REFERENCES queue(video_id),
        representative_id TEXT NOT NULL REFERENCES queue(video_id),
        noise INTEGER NOT NULL CHECK(noise IN (0,1)),
        PRIMARY KEY(run_id, video_id)
    )
    """,
)
_SCHEMA_V7 = (
    """
    CREATE TABLE extraction_fragments (
        video_id TEXT NOT NULL REFERENCES queue(video_id),
        revision TEXT NOT NULL,
        version TEXT NOT NULL,
        stage TEXT NOT NULL CHECK(stage IN ('extract','delta')),
        ordinal INTEGER NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('saved','failed_raw')),
        accepted INTEGER NOT NULL,
        rejected INTEGER NOT NULL,
        receipt_id TEXT REFERENCES operations(receipt_id),
        saved_at REAL NOT NULL,
        PRIMARY KEY(video_id, revision, version, stage, ordinal)
    )
    """,
    """
    CREATE TABLE evidence_proofs (
        mechanism_id TEXT NOT NULL,
        video_id TEXT NOT NULL,
        revision TEXT NOT NULL,
        first_cue INTEGER NOT NULL,
        quote TEXT NOT NULL,
        last_cue INTEGER NOT NULL CHECK(last_cue >= first_cue),
        similarity REAL NOT NULL CHECK(similarity BETWEEN 0.85 AND 1.0),
        algorithm TEXT NOT NULL,
        checked_at REAL NOT NULL,
        PRIMARY KEY(mechanism_id, video_id, revision, first_cue, quote),
        FOREIGN KEY(mechanism_id, video_id, revision, first_cue, quote)
            REFERENCES evidence(mechanism_id, video_id, transcript_sha256, cue_index, quote),
        FOREIGN KEY(video_id, revision, last_cue) REFERENCES cues(video_id, transcript_sha256, cue_index)
    )
    """,
)
_SCHEMA_V8 = (
    """
    CREATE TABLE delta_context (
        video_id TEXT NOT NULL REFERENCES queue(video_id),
        revision TEXT NOT NULL,
        version TEXT NOT NULL,
        ordinal INTEGER NOT NULL,
        context_json TEXT NOT NULL,
        PRIMARY KEY(video_id, revision, version, ordinal)
    )
    """,
    """
    CREATE TABLE delta_decisions (
        video_id TEXT NOT NULL,
        revision TEXT NOT NULL,
        version TEXT NOT NULL,
        ordinal INTEGER NOT NULL,
        decision_index INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('NO','new_evidence','new_mechanism','unresolved')),
        mechanism_id TEXT REFERENCES mechanisms(id),
        PRIMARY KEY(video_id, revision, version, ordinal, decision_index),
        FOREIGN KEY(video_id, revision, version, ordinal)
            REFERENCES delta_context(video_id, revision, version, ordinal)
    )
    """,
    """
    CREATE TABLE evidence_context (
        mechanism_id TEXT NOT NULL,
        video_id TEXT NOT NULL,
        revision TEXT NOT NULL,
        first_cue INTEGER NOT NULL,
        quote TEXT NOT NULL,
        relation TEXT NOT NULL,
        context TEXT NOT NULL,
        PRIMARY KEY(mechanism_id, video_id, revision, first_cue, quote, relation),
        FOREIGN KEY(mechanism_id, video_id, revision, first_cue, quote)
            REFERENCES evidence_proofs(mechanism_id, video_id, revision, first_cue, quote)
    )
    """,
)
_SCHEMA_V9 = (
    """
    CREATE TABLE daily_digests (
        issue_id TEXT PRIMARY KEY,
        local_date TEXT NOT NULL UNIQUE,
        timezone TEXT NOT NULL,
        public_json TEXT NOT NULL,
        script TEXT NOT NULL,
        weekly_json TEXT
    )
    """,
    "CREATE TABLE attention_alerts (kind TEXT PRIMARY KEY, local_date TEXT NOT NULL)",
    """
    CREATE TABLE owner_assessments (
        mechanism_id TEXT PRIMARY KEY REFERENCES mechanisms(id),
        judgement TEXT NOT NULL CHECK(judgement IN ('accepted','questionable','rejected','unresolved')),
        read INTEGER NOT NULL CHECK(read IN (0,1))
    )
    """,
)
_SCHEMA_V10 = (
    """
    CREATE TABLE delivery_jobs (
        issue_id TEXT PRIMARY KEY REFERENCES daily_digests(issue_id),
        target_hash TEXT NOT NULL,
        audio_sha TEXT,
        audio_seconds REAL CHECK(audio_seconds BETWEEN 300 AND 420),
        page_url TEXT,
        message_id INTEGER CHECK(message_id > 0),
        CHECK(page_url IS NULL OR audio_sha IS NOT NULL),
        CHECK(message_id IS NULL OR page_url IS NOT NULL)
    )
    """,
)
_SCHEMA_V11 = (
    "CREATE TABLE restore_fence (id INTEGER PRIMARY KEY CHECK(id=1), restored_at REAL NOT NULL)",
    """
    CREATE TABLE worker_heartbeat (
        id INTEGER PRIMARY KEY CHECK(id=1),
        last_seen REAL NOT NULL,
        last_progress REAL NOT NULL
    )
    """,
)
_SCHEMA_V12 = (
    """
    CREATE TABLE worker_scans (
        local_date TEXT PRIMARY KEY,
        attempts INTEGER NOT NULL,
        completed INTEGER NOT NULL CHECK(completed IN (0,1)),
        retry_at REAL NOT NULL
    )
    """,
)
_MIGRATIONS = {
    1: _SCHEMA_V2,
    2: OPERATIONS_SCHEMA,
    3: _SCHEMA_V4,
    4: _SCHEMA_V5,
    5: BATCH_SCHEMA,
    6: _SCHEMA_V7,
    7: _SCHEMA_V8,
    8: _SCHEMA_V9,
    9: _SCHEMA_V10,
    10: _SCHEMA_V11,
    11: _SCHEMA_V12,
    12: (
        "CREATE TABLE restore_decisions (at REAL NOT NULL, action TEXT NOT NULL,"
        " evidence_hash TEXT, operation_count INTEGER NOT NULL)",
    ),
}
_SCHEMA_VERSION = 13
_NEXT = {
    "pending": "fetched",
    "fetched": "quick_done",
    "quick_done": "fetched_full",
    "fetched_full": "extracted",
    "extracted": "done",
}
_SAFE_ERROR_CATEGORIES = frozenset(
    {
        "auth_failed",
        "child_killed",
        "http_403",
        "http_429",
        "no_subtitles",
        "parse_error",
        "timeout",
        "unknown",
    }
)


def _safe_error_category(error: str) -> str:
    return error if error in _SAFE_ERROR_CATEGORIES else "[redacted]"


@dataclass(frozen=True)
class Claim:
    video_id: str
    owner: str
    token: int
    status: str
    payload: dict[str, Any]


class LostLeaseError(RuntimeError):
    """The caller no longer owns the unexpired step lease."""


class SQLiteStore:
    """Open explicitly; never hold a transaction across external calls."""

    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = path
        self.read_only = read_only
        self._connection: sqlite3.Connection | None = None

    @property
    def connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("store must be entered before use")
        return self._connection

    def __enter__(self) -> Self:
        if self._connection is not None:
            raise RuntimeError("store is already open")
        if self.read_only:
            self._connection = sqlite3.connect(
                self.path.resolve().as_uri() + "?mode=ro", timeout=5, uri=True
            )
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._connection = sqlite3.connect(self.path, timeout=5)
        self.connection.row_factory = sqlite3.Row
        try:
            version = self.connection.execute("PRAGMA user_version").fetchone()[0]
            if self.read_only:
                table = self.connection.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name='queue' AND type='table'"
                ).fetchone()
                if not 1 <= version <= _SCHEMA_VERSION or table is None:
                    raise ValueError("unsupported queue schema")
                self.connection.execute("BEGIN")
                return self
            if not 0 <= version <= _SCHEMA_VERSION:
                raise ValueError(f"unsupported SQLite schema version: {version}")
            self.connection.execute("PRAGMA foreign_keys=ON")
            for attempt in range(4):
                try:
                    self.connection.execute("PRAGMA journal_mode=WAL")
                    break
                except sqlite3.OperationalError as error:
                    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
                    if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or attempt == 3:
                        raise
                    time.sleep(0.05 * (2**attempt))
            self.connection.execute("PRAGMA synchronous=FULL")
            self.connection.execute("BEGIN IMMEDIATE")
            version = self.connection.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= version <= _SCHEMA_VERSION:
                raise ValueError(f"unsupported SQLite schema version: {version}")
            if version == 0:
                # executescript would commit before executing the schema.
                for statement in _SCHEMA.split(";"):
                    if statement.strip():
                        self.connection.execute(statement)
                version = 1
            if version < _SCHEMA_VERSION:
                for migration in range(version, _SCHEMA_VERSION):
                    for statement in _MIGRATIONS[migration]:
                        self.connection.execute(statement)
                self.connection.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            self.connection.close()
            self._connection = None
            raise
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.connection.close()
        self._connection = None

    def enqueue(self, video_id: str, *, channel: str = "") -> None:
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) is None:
            raise ValueError("invalid YouTube video_id")
        with self.connection:
            self.connection.execute(
                "INSERT INTO queue(video_id,url,source_channel) VALUES (?,?,?) "
                "ON CONFLICT(video_id) DO NOTHING",
                (video_id, f"https://www.youtube.com/watch?v={video_id}", channel),
            )

    def get_channel_watermark(self, channel: str, source_fingerprint: str) -> dict[str, Any] | None:
        """Return completion state only for the exact source/scanner contract."""
        row = self.connection.execute(
            "SELECT * FROM channel_watermarks WHERE channel=? AND source_fingerprint=?",
            (channel, source_fingerprint),
        ).fetchone()
        return dict(row) if row is not None else None

    def checkpoint_channel_scan(
        self,
        channel: str,
        source_fingerprint: str,
        video_ids: Iterable[str],
        *,
        complete: bool,
        cursor: str | None,
        now: float | None = None,
    ) -> None:
        """Atomically enqueue a local inventory and checkpoint its scan outcome.

        The caller must prove completeness; capped, interrupted or failed scans
        must pass complete=False. The iterable must read local data only: no
        external work is permitted while this transaction holds the write lock.
        """
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            now = time.time() if now is None else now
            previous = self.get_channel_watermark(channel, source_fingerprint)
            for video_id in video_ids:
                if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) is None:
                    raise ValueError("invalid YouTube video_id")
                self.connection.execute(
                    "INSERT INTO queue(video_id,url,source_channel) VALUES (?,?,?) "
                    "ON CONFLICT(video_id) DO NOTHING",
                    (video_id, f"https://www.youtube.com/watch?v={video_id}", channel),
                )
            saved_cursor = cursor if complete else previous["cursor"] if previous else None
            completed_at = now if complete else previous["last_complete_at"] if previous else None
            self.connection.execute(
                "INSERT INTO channel_watermarks "
                "(channel,source_fingerprint,cursor,last_scan_at,last_complete_at) "
                "VALUES (?,?,?,?,?) ON CONFLICT(channel) DO UPDATE SET "
                "source_fingerprint=excluded.source_fingerprint,cursor=excluded.cursor,"
                "last_scan_at=excluded.last_scan_at,last_complete_at=excluded.last_complete_at",
                (channel, source_fingerprint, saved_cursor, now, completed_at),
            )

    def count(self) -> int:
        return int(self.connection.execute("SELECT count(*) FROM queue").fetchone()[0])

    def status_summary(self, *, now: float | None = None) -> dict[str, Any]:
        """Return an operator-safe snapshot of queue health.

        The method deliberately returns counts and bounded error samples only;
        payloads (which may contain transcripts) are never exposed by the CLI.
        """
        now = time.time() if now is None else now
        by_status = {
            str(row["status"]): int(row["count"])
            for row in self.connection.execute(
                "SELECT status, count(*) AS count FROM queue GROUP BY status ORDER BY status"
            )
        }
        errors = [
            {
                "video_id": str(row["video_id"]),
                "status": str(row["status"]),
                "error": _safe_error_category(str(row["last_error"])),
            }
            for row in self.connection.execute(
                "SELECT video_id, status, last_error FROM queue "
                "WHERE last_error IS NOT NULL AND last_error != '' "
                "ORDER BY rowid DESC LIMIT 20"
            )
        ]
        active_leases = int(
            self.connection.execute(
                "SELECT count(*) FROM queue WHERE lease_until IS NOT NULL AND lease_until>?", (now,)
            ).fetchone()[0]
        )
        expired_leases = int(
            self.connection.execute(
                "SELECT count(*) FROM queue WHERE lease_until IS NOT NULL AND lease_until<=?",
                (now,),
            ).fetchone()[0]
        )
        retries = int(
            self.connection.execute("SELECT coalesce(sum(retries), 0) FROM queue").fetchone()[0]
        )
        skips = {}
        if self.connection.execute("PRAGMA user_version").fetchone()[0] >= 2:
            skips = {
                str(row["skip_reason"]): int(row["count"])
                for row in self.connection.execute(
                    "SELECT skip_reason, count(*) AS count FROM queue "
                    "WHERE skip_reason IS NOT NULL GROUP BY skip_reason"
                )
            }
        return {
            "total": self.count(),
            "by_status": by_status,
            "errors": errors,
            "retries": retries,
            "skips": skips,
            "active_leases": active_leases,
            "expired_leases": expired_leases,
            "external_states": {
                str(row["external_state"]): int(row["count"])
                for row in self.connection.execute(
                    "SELECT external_state, count(*) AS count FROM queue "
                    "GROUP BY external_state ORDER BY external_state"
                )
            },
        }

    def get(self, video_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM queue WHERE video_id=?", (video_id,)
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["payload"] = json.loads(result.pop("payload_json"))
        return result

    def claim(
        self,
        owner: str,
        *,
        now: float | None = None,
        lease_seconds: float = 1800,
        status: str | None = None,
        video_id: str | None = None,
    ) -> Claim | None:
        if not owner or lease_seconds <= 0:
            raise ValueError("owner and positive lease duration are required")
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            now = time.time() if now is None else now
            # Only one active step across all rows, not merely one owner per row.
            active = self.connection.execute(
                "SELECT 1 FROM queue WHERE lease_until>? LIMIT 1", (now,)
            ).fetchone()
            if active:
                return None
            row = self.connection.execute(
                "SELECT * FROM queue WHERE status NOT IN ('done','failed') "
                "AND skip_reason IS NULL "
                "AND next_attempt_at<=? AND (lease_until IS NULL OR lease_until<=?) "
                "AND external_state='none' AND (? IS NULL OR status=?) "
                "AND (? IS NULL OR video_id=?) ORDER BY rowid LIMIT 1",
                (now, now, status, status, video_id, video_id),
            ).fetchone()
            if row is None:
                return None
            token = int(row["lease_token"]) + 1
            self.connection.execute(
                "UPDATE queue SET lease_owner=?,lease_token=?,lease_until=? WHERE video_id=?",
                (owner, token, now + lease_seconds, row["video_id"]),
            )
            return Claim(
                row["video_id"], owner, token, row["status"], json.loads(row["payload_json"])
            )

    def _require_lease(self, claim: Claim, now: float) -> sqlite3.Row:
        row = self.connection.execute(
            "SELECT * FROM queue WHERE video_id=? AND lease_owner=? "
            "AND lease_token=? AND lease_until>? AND status=?",
            (claim.video_id, claim.owner, claim.token, now, claim.status),
        ).fetchone()
        if row is None:
            raise LostLeaseError("step lease expired or superseded")
        return cast(sqlite3.Row, row)

    def require_lease(self, claim: Claim) -> None:
        """Fence a compound result written in the caller's immediate transaction."""
        if not self.connection.in_transaction:
            raise RuntimeError("lease validation requires an active write transaction")
        self._require_lease(claim, time.time())

    def checkpoint(
        self, claim: Claim, status: str, payload: dict[str, Any], *, now: float | None = None
    ) -> None:
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            now = time.time() if now is None else now
            row = self._require_lease(claim, now)
            if _NEXT.get(claim.status) != status:
                raise ValueError("checkpoint must advance exactly one queue step")
            previous = json.loads(row["payload_json"])
            saved = dict(payload)
            for key in ("transcript_sha256", "transcript_status", "metadata", "quick"):
                if key in previous:
                    saved[key] = previous[key]
            encoded = json.dumps(saved, ensure_ascii=False, allow_nan=False)
            self.connection.execute(
                "UPDATE queue SET status=?,payload_json=?,lease_owner=NULL,lease_until=NULL,"
                "retries=0,next_attempt_at=0,last_error=NULL WHERE video_id=?",
                (status, encoded, claim.video_id),
            )

    def checkpoint_fetch(
        self,
        claim: Claim,
        payload: dict[str, Any],
        cues: list[dict[str, Any]],
        *,
        now: float | None = None,
    ) -> None:
        """Commit cues and fetch checkpoint together, fenced by the step lease."""
        saved = dict(payload)
        raw = saved.pop("raw_subtitles", None)
        encoded = json.dumps(saved, ensure_ascii=False, allow_nan=False)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            now = time.time() if now is None else now
            self._require_lease(claim, now)
            if claim.status != "pending":
                raise ValueError("fetch checkpoint requires pending status")
            skip_reason = None
            if payload.get("transcript_status") == "no_subs":
                if cues:
                    raise ValueError("a subtitle skip cannot contain cues")
                skip_reason = "no_subs"
            if raw is not None:
                self.connection.execute(
                    "INSERT INTO transcripts(video_id,transcript_sha256,format,raw_subtitles) "
                    "VALUES (?,?,?,?)",
                    (
                        claim.video_id,
                        payload["transcript_sha256"],
                        payload.get("subtitle_format"),
                        raw,
                    ),
                )
            for cue in cues:
                self.connection.execute(
                    "INSERT INTO cues(video_id,transcript_sha256,cue_index,start_sec,end_sec,text) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        claim.video_id,
                        payload["transcript_sha256"],
                        cue["cue_index"],
                        cue["start_sec"],
                        cue["end_sec"],
                        cue["text"],
                    ),
                )
            self.connection.execute(
                "UPDATE queue SET status='fetched',payload_json=?,lease_owner=NULL,lease_until=NULL,"
                "retries=0,next_attempt_at=0,last_error=NULL,skip_reason=? WHERE video_id=?",
                (encoded, skip_reason, claim.video_id),
            )

    def load_transcript(self, video_id: str, revision: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT format, raw_subtitles FROM transcripts WHERE video_id=? AND transcript_sha256=?",
            (video_id, revision),
        ).fetchone()
        return dict(row) if row is not None else None

    def load_cues(self, video_id: str) -> list[dict[str, Any]]:
        """Load the checkpoint's transcript revision, not an arbitrary saved revision."""
        item = self.get(video_id)
        if item is None:
            return []
        revision = item["payload"].get("transcript_sha256")
        return [
            dict(row)
            for row in self.connection.execute(
                "SELECT * FROM cues WHERE video_id=? AND transcript_sha256=? ORDER BY cue_index",
                (video_id, revision),
            )
        ]

    def release(self, claim: Claim, *, delay_seconds: float, now: float | None = None) -> None:
        """Defer a step whose dependency is blocked without consuming another attempt."""
        if delay_seconds < 0:
            raise ValueError("delay must be nonnegative")
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            now = time.time() if now is None else now
            self._require_lease(claim, now)
            self.connection.execute(
                "UPDATE queue SET lease_owner=NULL,lease_until=NULL,next_attempt_at=? WHERE video_id=?",
                (now + delay_seconds, claim.video_id),
            )

    def retry(
        self,
        claim: Claim,
        error: str,
        *,
        now: float | None = None,
        delay_seconds: float = 60,
        max_retries: int = 3,
        error_class: str | None = None,
    ) -> None:
        if delay_seconds < 0 or max_retries < 1:
            raise ValueError("retry delay must be nonnegative and retry cap positive")
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            now = time.time() if now is None else now
            row = self._require_lease(claim, now)
            retries = int(row["retries"]) + 1
            status = "failed" if retries >= max_retries else claim.status
            payload = json.loads(row["payload_json"])
            if error_class is not None:
                payload["error_class"] = _safe_error_category(error_class)
            self.connection.execute(
                "UPDATE queue SET status=?,retries=?,next_attempt_at=?,last_error=?,payload_json=?,"
                "lease_owner=NULL,lease_until=NULL WHERE video_id=?",
                (
                    status,
                    retries,
                    now + delay_seconds,
                    _safe_error_category(error_class or error),
                    json.dumps(payload),
                    claim.video_id,
                ),
            )
