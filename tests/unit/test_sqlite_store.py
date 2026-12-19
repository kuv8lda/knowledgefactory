"""Contracts for durable SQLite checkpoints and one-step fenced leases."""

from __future__ import annotations

import importlib
import signal
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier, Event
from typing import Any

import pytest


def store(path: Path) -> Any:
    return importlib.import_module("knowledge_factory.core.sqlite_store").SQLiteStore(path)


def test_channel_scan_checkpoint_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    with store(path) as db:
        db.enqueue("abcdefghijk", channel="manual")
        claim = db.claim("worker", now=90)
        db.checkpoint(claim, "fetched", {"saved": True}, now=91)
        db.checkpoint_channel_scan(
            "alpha",
            "fp1",
            iter(["abcdefghijk", "lmnopqrstuv", "lmnopqrstuv"]),
            complete=True,
            cursor="lmnopqrstuv",
            now=100,
        )
    with store(path) as db:
        assert db.count() == 2
        assert db.get("abcdefghijk")["source_channel"] == "manual"
        assert db.get("abcdefghijk")["payload"] == {"saved": True}
        assert db.get("lmnopqrstuv")["source_channel"] == "alpha"
        assert db.get_channel_watermark("alpha", "fp1") == {
            "channel": "alpha",
            "source_fingerprint": "fp1",
            "cursor": "lmnopqrstuv",
            "last_scan_at": 100,
            "last_complete_at": 100,
        }
        assert db.get_channel_watermark("other", "fp1") is None
        assert db.connection.execute("PRAGMA user_version").fetchone()[0] == 13


def test_incomplete_channel_scan_preserves_complete_marker(tmp_path: Path) -> None:
    with store(tmp_path / "queue.sqlite3") as db:
        db.checkpoint_channel_scan(
            "alpha",
            "fp1",
            ["abcdefghijk"],
            complete=True,
            cursor="abcdefghijk",
            now=100,
        )
        db.checkpoint_channel_scan(
            "alpha",
            "fp1",
            ["lmnopqrstuv"],
            complete=False,
            cursor="lmnopqrstuv",
            now=200,
        )
        marker = db.get_channel_watermark("alpha", "fp1")
        assert db.count() == 2
        assert marker["cursor"] == "abcdefghijk"
        assert marker["last_complete_at"] == 100
        assert marker["last_scan_at"] == 200
        db.checkpoint_channel_scan(
            "alpha",
            "fp1",
            [],
            complete=True,
            cursor=None,
            now=300,
        )
        marker = db.get_channel_watermark("alpha", "fp1")
        assert marker["cursor"] is None
        assert marker["last_complete_at"] == 300


def test_changed_fingerprint_invalidates_channel_completion(tmp_path: Path) -> None:
    with store(tmp_path / "queue.sqlite3") as db:
        db.checkpoint_channel_scan(
            "alpha",
            "fp1",
            ["abcdefghijk"],
            complete=True,
            cursor="abcdefghijk",
            now=100,
        )
        assert db.get_channel_watermark("alpha", "fp2") is None
        db.checkpoint_channel_scan(
            "alpha",
            "fp2",
            [],
            complete=False,
            cursor=None,
            now=200,
        )
        assert db.get_channel_watermark("alpha", "fp1") is None
        marker = db.get_channel_watermark("alpha", "fp2")
        assert marker["cursor"] is None
        assert marker["last_complete_at"] is None
        assert marker["last_scan_at"] == 200
        db.checkpoint_channel_scan(
            "alpha",
            "fp2",
            ["lmnopqrstuv"],
            complete=True,
            cursor="lmnopqrstuv",
            now=300,
        )
        assert db.get_channel_watermark("alpha", "fp2")["last_complete_at"] == 300


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("failure", ["invalid_id", "iterator_error"])
def test_channel_scan_rolls_back_queue_and_watermark(
    tmp_path: Path, existing: bool, failure: str
) -> None:
    def candidates():
        yield "lmnopqrstuv"
        if failure == "iterator_error":
            raise RuntimeError("interrupted inventory")
        yield "invalid"

    path = tmp_path / "queue.sqlite3"
    with store(path) as db:
        if existing:
            db.checkpoint_channel_scan(
                "alpha",
                "fp1",
                ["abcdefghijk"],
                complete=True,
                cursor="abcdefghijk",
                now=100,
            )
        before = db.get_channel_watermark("alpha", "fp1")
        with pytest.raises((ValueError, RuntimeError), match=r"invalid|interrupted"):
            db.checkpoint_channel_scan(
                "alpha",
                "fp2",
                candidates(),
                complete=True,
                cursor="lmnopqrstuv",
                now=200,
            )
        assert not db.connection.in_transaction
    with store(path) as db:
        assert db.count() == int(existing)
        assert db.get_channel_watermark("alpha", "fp1") == before
        assert db.get_channel_watermark("alpha", "fp2") is None
        assert db.get("lmnopqrstuv") is None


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
    with closing(sqlite3.connect(path)) as conn, conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"queue", "channel_watermarks", "cues", "mechanisms", "evidence"} <= tables
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 13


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
    with closing(sqlite3.connect(path)) as conn, conn:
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
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("PRAGMA user_version=99")
    with pytest.raises(ValueError, match="version"), store(path):
        pass
    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 99
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []


def test_cue_revision_foreign_key_and_timing_constraints(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    with store(path) as db:
        db.enqueue("abcdefghijk")
    with closing(sqlite3.connect(path)) as conn, conn:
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


@pytest.mark.parametrize("operation", ["claim", "checkpoint", "retry"])
def test_lease_clock_is_sampled_after_write_lock(
    tmp_path: Path,
    monkeypatch: Any,
    operation: str,
) -> None:
    module = importlib.import_module("knowledge_factory.core.sqlite_store")
    clock = [100.0]
    monkeypatch.setattr(module.time, "time", lambda: clock[0])
    path = tmp_path / "queue.sqlite3"
    locked, waiting = Event(), Event()

    def hold_lock() -> None:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            locked.set()
            assert waiting.wait(5)
            # Advance the clock while the caller is acquiring its write lock.
            clock[0] = 200.0
            conn.commit()

    with store(path) as db, ThreadPoolExecutor(max_workers=1) as executor:
        db.enqueue("abcdefghijk")
        claim = None if operation == "claim" else db.claim("worker", lease_seconds=10)
        future = executor.submit(hold_lock)
        assert locked.wait(5)
        db.connection.set_trace_callback(
            lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None
        )
        try:
            if operation == "claim":
                assert db.claim("worker", lease_seconds=10) is not None
                assert db.get("abcdefghijk")["lease_until"] == 210.0
            else:
                with pytest.raises(module.LostLeaseError):
                    if operation == "checkpoint":
                        db.checkpoint(claim, "fetched", {})
                    else:
                        db.retry(claim, "temporary")
                assert db.get("abcdefghijk")["status"] == "pending"
        finally:
            waiting.set()
            future.result(timeout=5)


def test_transient_wal_busy_is_retried(tmp_path: Path, monkeypatch: Any) -> None:
    original_connect = sqlite3.connect
    failures = [1]

    class BusyConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
            if sql == "PRAGMA journal_mode=WAL" and failures[0]:
                failures[0] -= 1
                error = sqlite3.OperationalError("database is locked")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise error
            return super().execute(sql, parameters)

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        return original_connect(*args, factory=BusyConnection, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    with store(tmp_path / "queue.sqlite3") as db:
        db.enqueue("abcdefghijk")
        assert db.count() == 1
    assert failures == [0]


def test_concurrent_fresh_initialization(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    barrier = Barrier(8)

    def open_store(_: int) -> int:
        barrier.wait(timeout=10)
        with store(path) as db:
            db.enqueue("abcdefghijk")
            return db.count()

    with ThreadPoolExecutor(max_workers=8) as executor:
        assert list(executor.map(open_store, range(8))) == [1] * 8


def test_status_summary_reports_health_without_payloads(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    with store(path) as db:
        db.enqueue("abcdefghijk")
        db.enqueue("lmnopqrstuv")
        claim = db.claim("worker", now=100, lease_seconds=20)
        assert claim is not None
        db.retry(claim, "temporary provider failure", now=101, error_class="timeout")
        summary = db.status_summary(now=110)

    assert summary["total"] == 2
    assert summary["by_status"] == {"pending": 2}
    assert summary["retries"] == 1
    assert summary["active_leases"] == 0
    assert summary["errors"][0]["error"] == "timeout"
    assert "payload" not in summary["errors"][0]


def test_v1_migrations_keep_evidence_leases_triggers_and_raw_transcripts(tmp_path: Path) -> None:
    from knowledge_factory.core.sqlite_store import _SCHEMA

    path = tmp_path / "v1.sqlite3"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(_SCHEMA)
        conn.execute("PRAGMA user_version=1")
        conn.execute(
            "INSERT INTO queue(video_id,url,status,payload_json,lease_owner,lease_token,lease_until) "
            "VALUES ('abcdefghijk','fixture','fetched',?,'previous',7,120)",
            ('{"transcript_sha256":"r","raw_subtitles":"raw fixture","subtitle_format":"vtt"}',),
        )
        conn.execute(
            "INSERT INTO queue(video_id,url,status,payload_json) VALUES ('lmnopqrstuv','fixture',"
            "'fetched','{\"transcript_status\":\"no_subs\"}')"
        )
        conn.execute("INSERT INTO cues VALUES ('abcdefghijk','r',0,1,2,'quote')")
        conn.execute("INSERT INTO mechanisms(id,statement) VALUES ('m1','mechanism')")
        conn.execute("INSERT INTO evidence VALUES ('m1','abcdefghijk','r',0,'quote','verified')")
        conn.execute("CREATE TABLE fixture_audit (video_id TEXT)")
        conn.execute(
            "CREATE TRIGGER fixture_trigger AFTER INSERT ON queue BEGIN "
            "INSERT INTO fixture_audit VALUES (new.video_id); END"
        )

    with store(path) as db:
        assert db.connection.execute("PRAGMA user_version").fetchone()[0] == 13
        assert db.connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.connection.execute("SELECT quote FROM evidence").fetchone()[0] == "quote"
        assert db.get("abcdefghijk")["lease_token"] == 7
        assert db.get("abcdefghijk")["lease_owner"] == "previous"
        assert db.status_summary(now=119)["skips"] == {"no_subs": 1}
        claim = db.claim("new", status="fetched", now=120)
        assert claim.video_id == "abcdefghijk"
        db.checkpoint(claim, "quick_done", {"other": True}, now=121)
        assert db.load_cues("abcdefghijk")[0]["text"] == "quote"
        assert db.load_transcript("abcdefghijk", "r") == {
            "format": "vtt",
            "raw_subtitles": "raw fixture",
        }
        assert db.claim("new", status="fetched", now=122) is None
        db.enqueue("wxyzABCDEFG")
        assert db.connection.execute("SELECT video_id FROM fixture_audit").fetchone()[0] == (
            "wxyzABCDEFG"
        )


@pytest.mark.parametrize("crash_point", ["before_claim", "before_checkpoint", "after_checkpoint"])
def test_sigkill_leaves_only_unfinished_fetch_eligible(tmp_path: Path, crash_point: str) -> None:
    path = tmp_path / "queue.sqlite3"
    with store(path) as db:
        db.enqueue("abcdefghijk")

    script = """
import os
import signal
import sys
from pathlib import Path
from knowledge_factory.core.sqlite_store import SQLiteStore

with SQLiteStore(Path(sys.argv[1])) as db:
    if sys.argv[2] == "before_claim":
        os.kill(os.getpid(), signal.SIGKILL)
    claim = db.claim("crashing", now=100, lease_seconds=10)
    if sys.argv[2] == "before_checkpoint":
        os.kill(os.getpid(), signal.SIGKILL)
    db.checkpoint_fetch(
        claim, {"transcript_sha256": "r", "raw_subtitles": "fixture raw"},
        [{"cue_index": 0, "start_sec": 1, "end_sec": 2, "text": "quote"}], now=101,
    )
    os.kill(os.getpid(), signal.SIGKILL)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(path), crash_point],
        check=False,
        timeout=15,
    )
    assert result.returncode == -signal.SIGKILL
    with store(path) as db:
        saved = crash_point == "after_checkpoint"
        assert len(db.load_cues("abcdefghijk")) == int(saved)
        claim = db.claim("restarted", status="pending", now=110)
        if saved:
            assert claim is None
        else:
            assert claim is not None
            db.checkpoint_fetch(
                claim,
                {"transcript_sha256": "r", "raw_subtitles": "fixture raw"},
                [{"cue_index": 0, "start_sec": 1, "end_sec": 2, "text": "quote"}],
                now=111,
            )
        assert len(db.load_cues("abcdefghijk")) == 1
        assert db.load_transcript("abcdefghijk", "r")["raw_subtitles"] == "fixture raw"
