"""R26 synthetic public Telegram intake: independent DB, replay and authorization fences."""

import hashlib
import json
import sqlite3
from contextlib import closing

import pytest

from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.ingest import telegram_intake
from knowledge_factory.ingest.telegram_intake import ApprovedTelegramSource, TelegramIntakeStore

CHANNEL = 987654321


def _approval(channel=CHANNEL, alias="DemoNews", ref="fixture-approval-1", allowed=True):
    return ApprovedTelegramSource(
        channel_id=channel,
        verified_public_username=alias,
        approval_ref=ref,
        allow_offline_text=allowed,
    )


def _message(message_id, text, *, date="1798761600"):
    return {"type": "message", "id": message_id, "date_unixtime": date, "text": text}


def _export(*messages, channel=CHANNEL):
    return json.dumps(
        {"type": "public_channel", "id": channel, "messages": messages},
        ensure_ascii=False,
    ).encode()


@pytest.fixture
def sidecar(tmp_path):
    tmp_path.chmod(0o700)
    directory = tmp_path / "intake"
    directory.mkdir(mode=0o700)
    return directory / "telegram.sqlite3"


def test_reopen_and_replay_stages_each_message_once_without_touching_youtube(tmp_path, sidecar):
    queue_path = tmp_path / "queue.sqlite3"
    with SQLiteStore(queue_path) as queue:
        queue.enqueue("abcdefghijk")
        before = queue.status_summary()["by_status"]
    before_bytes = hashlib.sha256(queue_path.read_bytes()).hexdigest()
    raw = _export(_message(11, "Second public text"), _message(7, "First public text"))
    approved = _approval()
    with TelegramIntakeStore(sidecar) as intake:
        receipt = intake.import_public_export(raw, approval=approved)
        assert (receipt.new_messages, receipt.new_revisions, receipt.duplicates) == (2, 2, 0)
        assert receipt.new_conflicts == 0
        items = intake.ready_sources(approval=approved, limit=1)
        assert len(items) == 1
        assert items[0].identity.stable_key == f"telegram:{CHANNEL}:7"
        assert items[0].identity.citation_url == "https://t.me/demonews/7"
        assert items[0].text == "First public text"
        assert items[0].revision_sha256 == hashlib.sha256(items[0].text.encode()).hexdigest()
        assert int(items[0].published_at.timestamp()) == 1798761600
    assert sidecar.stat().st_mode & 0o077 == 0
    with TelegramIntakeStore(sidecar) as intake:
        replay = intake.import_public_export(raw, approval=approved)
        assert (replay.new_messages, replay.new_revisions, replay.duplicates) == (0, 0, 2)
        assert intake.status(approval=approved).ready == 2
        assert intake.status(approval=approved).revisions == 2
        items = intake.ready_sources(approval=approved, limit=10)
        assert [item.identity.stable_key for item in items] == [
            f"telegram:{CHANNEL}:7",
            f"telegram:{CHANNEL}:11",
        ]
    assert hashlib.sha256(queue_path.read_bytes()).hexdigest() == before_bytes
    with SQLiteStore(queue_path) as queue:
        assert queue.status_summary()["by_status"] == before == {"pending": 1}
        assert queue.get("abcdefghijk")["url"] == "https://www.youtube.com/watch?v=abcdefghijk"
        assert queue.connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_conflicting_revision_is_quarantined_and_never_automatically_reselected(sidecar):
    approved = _approval()
    first = _export(_message(7, "Version one"), _message(8, "Independent message"))
    edited = _export(_message(7, "Version two"))
    with TelegramIntakeStore(sidecar) as intake:
        intake.import_public_export(first, approval=approved)
        receipt = intake.import_public_export(edited, approval=approved)
        assert (receipt.new_messages, receipt.new_revisions, receipt.new_conflicts) == (0, 1, 1)
        assert intake.status(approval=approved).conflicted == 1
        assert intake.status(approval=approved).revisions == 3
        assert [item.identity.stable_key for item in intake.ready_sources(approval=approved)] == [
            f"telegram:{CHANNEL}:8"
        ]
    with TelegramIntakeStore(sidecar) as intake:
        replay = intake.import_public_export(first, approval=approved)
        assert replay.duplicates == 2
        assert replay.new_conflicts == 0
        assert intake.status(approval=approved).conflicted == 1
        assert intake.status(approval=approved).ready == 1


@pytest.mark.parametrize(
    "approved",
    [
        _approval(allowed=False),
        _approval(ref=""),
        _approval(ref="unapproved reference"),
        _approval(alias="https://t.me/DemoNews"),
        _approval(channel=True),
    ],
)
def test_missing_or_invalid_local_rights_reject_import_and_read(sidecar, approved):
    with TelegramIntakeStore(sidecar) as intake:
        with pytest.raises(ValueError):
            intake.import_public_export(_export(_message(1, "Text")), approval=approved)
        with pytest.raises(ValueError):
            intake.ready_sources(approval=approved)
        assert intake.status(approval=_approval()).ready == 0


def test_wrong_channel_and_authorization_change_fail_closed(sidecar):
    with TelegramIntakeStore(sidecar) as intake:
        with pytest.raises(ValueError, match="verified channel ID"):
            intake.import_public_export(
                _export(_message(1, "Text"), channel=CHANNEL + 1), approval=_approval()
            )
        intake.import_public_export(_export(_message(1, "Text")), approval=_approval())
        for changed in (_approval(alias="ChangedAlias"), _approval(ref="new-approval")):
            with pytest.raises(ValueError, match="approval does not match"):
                intake.import_public_export(_export(_message(2, "Text")), approval=changed)
            with pytest.raises(ValueError, match="approval does not match"):
                intake.ready_sources(approval=changed)
        with pytest.raises(ValueError, match="explicit offline Telegram text approval"):
            intake.ready_sources(approval=_approval(allowed=False))
        assert intake.status(approval=_approval()).ready == 1


def test_second_channel_same_message_and_text_is_not_a_duplicate(sidecar):
    first, second = _approval(), _approval(channel=CHANNEL + 1, alias="SecondNews")
    with TelegramIntakeStore(sidecar) as intake:
        for approved in (first, second):
            result = intake.import_public_export(
                _export(_message(7, "Same text"), channel=approved.channel_id), approval=approved
            )
            assert result.new_messages == 1
        keys = {
            intake.ready_sources(approval=approved)[0].identity.stable_key
            for approved in (first, second)
        }
        assert keys == {f"telegram:{CHANNEL}:7", f"telegram:{CHANNEL + 1}:7"}


def test_timestamp_mismatch_rolls_back_whole_batch_even_after_prior_inserts(sidecar):
    approved = _approval()
    with TelegramIntakeStore(sidecar) as intake:
        intake.import_public_export(_export(_message(8, "Known")), approval=approved)
        bad = _export(_message(7, "New"), _message(8, "Known", date="1798761601"))
        with pytest.raises(ValueError, match="publication timestamp"):
            intake.import_public_export(bad, approval=approved)
        assert intake.status(approval=approved).ready == 1
        assert intake.status(approval=approved).revisions == 1
        assert intake.ready_sources(approval=approved)[0].identity.stable_key.endswith(":8")


@pytest.mark.parametrize(
    "limit_name,limit_value",
    [("MAX_INTAKE_MESSAGES", 1), ("MAX_INTAKE_REVISIONS", 1), ("MAX_TEXT_STORAGE_BYTES", 5)],
)
def test_intake_capacity_blocks_atomically(sidecar, monkeypatch, limit_name, limit_value):
    monkeypatch.setattr(telegram_intake, limit_name, limit_value)
    raw = _export(_message(1, "Abc"), _message(2, "Def"))
    approved = _approval()
    with TelegramIntakeStore(sidecar) as intake:
        with pytest.raises(ValueError, match="intake capacity"):
            intake.import_public_export(raw, approval=approved)
        assert intake.status(approval=approved).ready == 0
        assert intake.status(approval=approved).revisions == 0
    with TelegramIntakeStore(sidecar) as intake:
        result = intake.import_public_export(_export(_message(1, "Abc")), approval=approved)
        assert result.new_messages == 1


def test_legacy_database_and_symlink_are_rejected_without_writes(tmp_path, sidecar):
    queue_path = tmp_path / "original.sqlite3"
    with SQLiteStore(queue_path) as queue:
        queue.enqueue("abcdefghijk")
    queue_path.chmod(0o600)
    before = hashlib.sha256(queue_path.read_bytes()).hexdigest()
    with (
        pytest.raises(ValueError, match="unsupported Telegram intake"),
        TelegramIntakeStore(queue_path),
    ):
        pytest.fail("legacy queue must not be opened by Telegram intake")
    alias = sidecar.parent / "symlink.sqlite3"
    alias.symlink_to(queue_path)
    with pytest.raises(ValueError, match="private regular file"), TelegramIntakeStore(alias):
        pytest.fail("symlink must not be opened")
    assert hashlib.sha256(queue_path.read_bytes()).hexdigest() == before


def test_nonprivate_directory_and_invalid_read_limits_fail_closed(tmp_path, sidecar):
    public_dir = tmp_path / "unsafe"
    public_dir.mkdir(mode=0o755)
    public_dir.chmod(0o755)
    with (
        pytest.raises(ValueError, match="private intake directory"),
        TelegramIntakeStore(public_dir / "intake.sqlite3"),
    ):
        pytest.fail("uncontrolled directory must not be used")
    assert not (public_dir / "intake.sqlite3").exists()
    with TelegramIntakeStore(sidecar) as intake:
        for limit in (0, True, 1001):
            with pytest.raises(ValueError, match="read limit"):
                intake.ready_sources(approval=_approval(), limit=limit)


def test_stored_text_hash_mismatch_cannot_be_exposed_and_schema_remains_intact(sidecar):
    approved = _approval()
    with TelegramIntakeStore(sidecar) as intake:
        intake.import_public_export(_export(_message(1, "Original")), approval=approved)
    with closing(sqlite3.connect(sidecar)) as conn, conn:
        conn.execute("UPDATE telegram_revisions SET text='corrupted'")
    with (
        TelegramIntakeStore(sidecar) as intake,
        pytest.raises(ValueError, match="stored text revision"),
    ):
        intake.ready_sources(approval=approved)
    with closing(sqlite3.connect(sidecar)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
