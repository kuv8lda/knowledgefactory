"""Offline recovery gate. Never infer absence of an external effect from an old backup."""

from __future__ import annotations

import json
import math
import sqlite3
import time
from pathlib import Path
from typing import Any

from ..core.operations import canonical_json, request_fingerprint
from ..core.sqlite_store import SQLiteStore
from ..pipeline.delivery import _PAGE, page_nodes, verified_audio
from ..pipeline.digest import SCRIPT_VERSION
from .backup import _hash, _media


class RecoveryBlockedError(ValueError):
    """Fixed diagnostic safe for the operator terminal."""


def _issues(conn: sqlite3.Connection, root: Path) -> list[list[Any]]:
    expected = _media(conn)
    audio = root / "audio"
    if (
        audio.is_symlink()
        or not audio.is_dir()
        or audio.stat().st_mode & 0o077
        or {p.name for p in audio.iterdir()} != set(expected)
    ):
        raise RecoveryBlockedError("audio inventory is missing or unsafe")
    for name, digest in expected.items():
        path = audio / name
        if (
            path.is_symlink()
            or not path.is_file()
            or path.stat().st_mode & 0o077
            or _hash(path) != digest
        ):
            raise RecoveryBlockedError("audio integrity failed")
        verified_audio(path)
    issues = []
    for row in conn.execute(
        "SELECT d.*,j.audio_sha,j.page_url,j.message_id FROM daily_digests d "
        "LEFT JOIN delivery_jobs j USING(issue_id) ORDER BY d.issue_id"
    ):
        public = json.loads(row["public_json"])
        version = public.get("script_version")
        fingerprint = request_fingerprint(row["script"])
        if version != SCRIPT_VERSION or public.get("script_hash") != fingerprint:
            raise RecoveryBlockedError("missing or inconsistent script version")
        page_nodes(public)
        key = row["issue_id"]
        url, message = row["page_url"], row["message_id"]
        if url is not None and not _PAGE.fullmatch(url):
            raise RecoveryBlockedError("invalid page URL")
        for stage, field, value in (
            ("tts", "sha256", row["audio_sha"]),
            ("page", "url", url),
            ("telegram", "message_id", message),
        ):
            receipt = conn.execute(
                "SELECT result_json FROM operations WHERE operation_key=? AND state='settled'",
                (f"{key}:{stage}",),
            ).fetchone()
            recorded = json.loads(receipt[0]).get(field) if receipt else None
            if recorded != value:
                raise RecoveryBlockedError("delivery history needs local receipt recovery")
        issues.append([key, version, fingerprint, row["audio_sha"], url, message])
    return issues


def reconcile(directory: Path, history: dict[str, Any], *, approve: str | None = None) -> str:
    """Preview is read-only. Approval binds the exact external inventory to this restore."""
    path = directory / "queue.sqlite3"
    if (
        directory.is_symlink()
        or directory.stat().st_mode & 0o077
        or not path.is_file()
        or path.is_symlink()
        or path.stat().st_mode & 0o077
    ):
        raise RecoveryBlockedError("private restored directory and database required")
    with SQLiteStore(path, read_only=approve is None) as db, db.connection as conn:
        if approve is not None:
            conn.execute("BEGIN IMMEDIATE")
        fence = conn.execute("SELECT restored_at FROM restore_fence WHERE id=1").fetchone()
        through = history.get("through")
        if (
            not fence
            or history.get("complete") is not True
            or not isinstance(through, (int, float))
            or not math.isfinite(through)
            or not fence[0] <= through <= time.time()
        ):
            raise RecoveryBlockedError("independent history coverage through restoration required")
        if (
            conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            or conn.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise RecoveryBlockedError("SQLite integrity check failed")
        operations = []
        for row in conn.execute("SELECT * FROM operations ORDER BY operation_key"):
            if row["state"] == "prepared" and row["attempts"] == 0:
                continue
            if row["state"] == "rejected":
                operations.append([row["operation_key"], row["request_hash"], "rejected", 0])
                continue
            if (
                row["state"] != "settled"
                or row["actual_nanos"] is None
                or row["actual_nanos"] > row["reserve_nanos"]
                or not row["receipt_id"]
                or row["receipt_id"].startswith("tts-artifact:")
            ):
                raise RecoveryBlockedError("unresolved operation or disputed charge")
            operations.append(
                [row["operation_key"], row["request_hash"], row["receipt_id"], row["actual_nanos"]]
            )
        inventory = {"operations": operations, "issues": _issues(conn, directory)}
        if any(canonical_json(history.get(k)) != canonical_json(v) for k, v in inventory.items()):
            raise RecoveryBlockedError("external history differs from restored state")
        decision = request_fingerprint([fence[0], through, inventory])
        if approve is not None:
            if approve != decision:
                raise RecoveryBlockedError("decision does not match preview")
            conn.execute(
                "INSERT INTO restore_decisions VALUES (?,'resume',?,?)",
                (time.time(), decision, len(operations)),
            )
            conn.execute("DELETE FROM restore_fence WHERE id=1")
        return decision


def refence(directory: Path) -> None:
    path = directory / "queue.sqlite3"
    if not path.is_file() or path.is_symlink():
        raise RecoveryBlockedError("restored database required")
    with SQLiteStore(path) as db, db.connection as conn:
        conn.execute("BEGIN IMMEDIATE")
        now = time.time()
        conn.execute("INSERT OR REPLACE INTO restore_fence VALUES (1,?)", (now,))
        conn.execute("INSERT INTO restore_decisions VALUES (?,'stop',NULL,0)", (now,))
