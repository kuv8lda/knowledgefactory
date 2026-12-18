"""Private backup, restore fencing and monitor restart fixtures."""

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from knowledge_factory.core.config import AppSettings
from knowledge_factory.core.operations import (
    OperationBlockedError,
    OperationLedger,
    OperationRequest,
    Tariff,
)
from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.ingest.youtube import SubtitleFetchError, fetch_cued_transcript
from knowledge_factory.ops.backup import create_backup, restore_backup, send_private_snapshot
from knowledge_factory.ops.monitor import collect_alerts, notify_once, worker_mark


def test_online_backup_during_writes_restores_same_counts_and_holds_external_posts(tmp_path):
    path = tmp_path / "queue.sqlite3"
    private = tmp_path / "config.local"
    private.mkdir()
    (private / ".env").write_text("SYNTHETIC_PRIVATE_KEY")
    planned = OperationRequest(
        "pending", "extract", "hash", Tariff("v1", "fixture", 1, 0, 1), 5, 0, archive=True
    )
    with SQLiteStore(path) as db:
        db.enqueue("abcdefghijk")
        ledger = OperationLedger(db)
        ledger.configure("archive", 50)
        ledger.prepare(planned)
    writing = Event()
    stop = Event()

    def writer():
        with SQLiteStore(path) as db:
            index = 0
            while not stop.is_set():
                db.enqueue(f"v{index:010d}")
                writing.set()
                index += 1
                stop.wait(0.002)

    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(writer)
        try:
            assert writing.wait(5)
            frozen = create_backup(path, tmp_path / "backup")
        finally:
            stop.set()
        future.result(timeout=5)
    assert frozen.counts["queue"] >= 2
    assert {child.name for child in frozen.directory.iterdir()} == {
        "queue.sqlite3.gz",
        "manifest.json",
    }
    assert frozen.directory.stat().st_mode & 0o777 == 0o700
    assert all((child.stat().st_mode & 0o777) == 0o600 for child in frozen.directory.iterdir())
    restored = restore_backup(frozen.directory, tmp_path / "restored")
    assert restored.counts == frozen.counts
    with SQLiteStore(restored.directory / "queue.sqlite3") as db:
        assert db.connection.execute("PRAGMA foreign_key_check").fetchall() == []
        ledger = OperationLedger(db)
        send = Mock()
        with pytest.raises(OperationBlockedError, match="restore"):
            ledger.execute(planned, send)
        send.assert_not_called()
        assert ledger.totals("archive")["reserved"] == 5
    sent = []
    send_private_snapshot(
        frozen,
        lambda _source, destination: destination.write_bytes(b"mock ciphertext"),
        lambda payload, checksum: sent.append((payload.read_bytes(), checksum)),
    )
    assert sent[0][0] == b"mock ciphertext" and sent[0][1] != frozen.sha256
    archive = frozen.directory / "queue.sqlite3.gz"
    archive.write_bytes(archive.read_bytes() + b"tampered")
    with pytest.raises(ValueError, match="checksum"):
        restore_backup(frozen.directory, tmp_path / "corrupt")
    assert not (tmp_path / "corrupt").exists()


def test_disk_pressure_pauses_backup(tmp_path, monkeypatch):
    path = tmp_path / "queue.sqlite3"
    with SQLiteStore(path):
        pass
    monkeypatch.setattr(
        "knowledge_factory.ops.backup.shutil.disk_usage",
        lambda _path: SimpleNamespace(used=95, total=100),
    )
    with pytest.raises(OSError, match="disk pressure"):
        create_backup(path, tmp_path / "backup")
    assert not (tmp_path / "backup").exists()


def test_monitor_detects_safe_categories_and_suppresses_retries_after_restart(tmp_path):
    path = tmp_path / "queue.sqlite3"
    with SQLiteStore(path) as db:
        worker_mark(db, progressed=True)
        ledger = OperationLedger(db)
        ledger.configure("archive", 10)
        planned = OperationRequest(
            "unconfirmed", "tts", "hash", Tariff("v1", "fixture", 1, 0, 1), 10, 0, archive=True
        )
        ledger.prepare(planned)
        ledger.claim_send(planned.key)
        db.enqueue("abcdefghijk")
        with db.connection:
            db.connection.execute("UPDATE queue SET retries=3,last_error='auth_failed'")
    observed = collect_alerts(
        path,
        tmp_path,
        service_result="start-limit-hit",
        now=time.time() + 86_401,
        usage=lambda _path: 0.95,
    )
    assert set(observed) == {
        "disk_above_80_percent",
        "worker_crash_loop",
        "worker_progress_stalled",
        "queue_retry_limit",
        "provider_authentication_failed",
        "provider_result_unknown",
        "allocated_budget_exhausted",
    }
    state = tmp_path / "monitor.sqlite3"
    send = Mock(side_effect=TimeoutError("response lost"))
    assert notify_once(state, observed, send, now=0) == 0
    assert notify_once(state, observed, send, now=30) == 0
    assert send.call_count == len(observed)
    with sqlite3.connect(state) as connection:
        assert connection.execute("SELECT count(*) FROM suppression").fetchone()[0] == len(observed)


def test_killed_child_does_not_checkpoint_partial_valid_vtt():
    def download(args, _settings, timeout):
        output = Path(args[args.index("-o") + 1].replace("%(ext)s", "en.vtt"))
        output.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nPartial fixture words.\n")
        return -9, "", ""

    with pytest.raises(SubtitleFetchError, match="child_killed"):
        fetch_cued_transcript(
            "https://www.youtube.com/watch?v=abcdefghijk", AppSettings(), download=download
        )
