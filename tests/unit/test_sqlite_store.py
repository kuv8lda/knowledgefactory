"""Contracts for durable SQLite checkpoints and one-step fenced leases."""

from __future__ import annotations

import importlib
import sqlite3
from pathlib import Path
from typing import Any

import pytest


def store(path: Path) -> Any:
    return importlib.import_module("knowledge_factory.core.sqlite_store").SQLiteStore(path)


def test_five_tables_and_reopen_preserve_work(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    with store(path) as db:
        db.enqueue("abcdefghijk", channel="alpha")
        claim = db.claim("worker", now=100, lease_seconds=10)
        db.checkpoint(claim, "fetched", {"transcript_sha256": "hash"}, now=101)
    with store(path) as db:
        db.enqueue("abcdefghijk", channel="beta")
        assert db.count() == 1
        item = db.get("abcdefghijk")
        assert item["status"] == "fetched"
        assert item["source_channel"] == "alpha"
        assert item["payload"] == {"transcript_sha256": "hash"}
        assert item["lease_owner"] is None
    with sqlite3.connect(path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"queue", "channel_watermarks", "cues", "mechanisms", "evidence"} <= tables
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1


def test_checkpoint_releases_lease_after_one_step(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    with store(path) as first, store(path) as second:
        first.enqueue("abcdefghijk")
        claim = first.claim("worker", now=100, lease_seconds=10)
        assert second.claim("other", now=101, lease_seconds=10) is None
        first.checkpoint(claim, "fetched", {"cues_saved": True}, now=102)
        next_step = second.claim("other", now=102, lease_seconds=10)
        assert next_step is not None
        assert next_step.status == "fetched"
        assert next_step.token > claim.token
        with pytest.raises(RuntimeError, match="lease"):
            first.checkpoint(claim, "quick_done", {}, now=103)


def test_expired_claim_cannot_write_even_with_same_owner(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    with store(path) as first, store(path) as second:
        first.enqueue("abcdefghijk")
        old = first.claim("worker", now=100, lease_seconds=10)
        with pytest.raises(RuntimeError, match="lease"):
            first.checkpoint(old, "fetched", {}, now=110)
        replacement = second.claim("worker", now=110, lease_seconds=10)
        assert replacement.token > old.token
        with pytest.raises(RuntimeError, match="lease"):
            first.retry(old, "stale", now=111, delay_seconds=20, max_retries=3)
        second.checkpoint(replacement, "fetched", {}, now=111)


@pytest.mark.parametrize("state", ["prepared", "submitted", "in_progress", "unknown"])
def test_uncertain_external_submission_is_not_claimed(tmp_path: Path, state: str) -> None:
    path = tmp_path / "queue.sqlite3"
    with store(path) as db:
        db.enqueue("abcdefghijk")
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE queue SET external_state=?", (state,))
    with store(path) as db:
        assert db.claim("worker", now=100, lease_seconds=10) is None


def test_retry_delay_cap_and_reenqueue_do_not_reset_work(tmp_path: Path) -> None:
    with store(tmp_path / "queue.sqlite3") as db:
        db.enqueue("abcdefghijk")
        first = db.claim("worker", now=100, lease_seconds=10)
        db.retry(first, "temporary", now=101, delay_seconds=20, max_retries=2)
        db.enqueue("abcdefghijk")
        assert db.claim("worker", now=120, lease_seconds=10) is None
        second = db.claim("worker", now=121, lease_seconds=10)
        assert second is not None
        db.retry(second, "again", now=122, delay_seconds=20, max_retries=2)
        db.enqueue("abcdefghijk")
        assert db.claim("worker", now=200, lease_seconds=10) is None
        assert db.get("abcdefghijk")["status"] == "failed"


def test_active_lease_blocks_other_items(tmp_path: Path) -> None:
    with store(tmp_path / "queue.sqlite3") as db:
        db.enqueue("abcdefghijk")
        db.enqueue("lmnopqrstuv")
        first = db.claim("worker", now=100, lease_seconds=10)
        assert first is not None
        assert db.claim("other", now=101, lease_seconds=10) is None


def test_unknown_schema_version_is_not_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA user_version=99")
    with pytest.raises(ValueError, match="version"):
        with store(path):
            pass
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 99
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []


def test_cue_revision_foreign_key_and_timing_constraints(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    with store(path) as db:
        db.enqueue("abcdefghijk")
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("INSERT INTO mechanisms(id, statement) VALUES ('m', 'mechanism')")
        conn.execute(
            "INSERT INTO cues(video_id, transcript_sha256, cue_index, start_sec, end_sec, text) "
            "VALUES ('abcdefghijk', 'hash-a', 0, 1, 2, 'quote')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO evidence(mechanism_id, video_id, transcript_sha256, cue_index, quote) "
                "VALUES ('m', 'abcdefghijk', 'hash-b', 0, 'quote')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO cues(video_id, transcript_sha256, cue_index, start_sec, end_sec, text) "
                "VALUES ('abcdefghijk', 'hash-a', 1, 5, 2, 'invalid')"
            )
        conn.execute(
            "INSERT INTO evidence(mechanism_id, video_id, transcript_sha256, cue_index, quote) "
            "VALUES ('m', 'abcdefghijk', 'hash-a', 0, 'quote')"
        )
