"""Decode actual local MP3 bytes and exercise external delivery with synthetic receipts."""

import json
import subprocess
from dataclasses import asdict, replace
from datetime import UTC, datetime
from unittest.mock import Mock

import httpx
import pytest
from imageio_ffmpeg import get_ffmpeg_exe

from knowledge_factory.core.operations import OperationBlockedError, OperationLedger, Tariff
from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.pipeline import delivery
from knowledge_factory.pipeline.delivery import (
    AudioReply,
    DeliveryWorker,
    HttpDeliveryTransport,
    SpeechRoute,
    verified_audio,
)

ISSUE = "1" * 64
CHAT = "-1001234567890"
VOICE = "fixture-voice"
URL = "https://telegra.ph/Synthetic-Issue-01"
TARIFF = Tariff("fixture-v1", "fixture-tts", 1, 0, 1)


@pytest.fixture(autouse=True)
def reviewed(monkeypatch):
    route = SpeechRoute(
        **asdict(TARIFF),
        unit="unicode_codepoint",
        voice=VOICE,
        speed=None,
        max_input=5000,
        expires_at=4_000_000_000,
    )
    monkeypatch.setattr(delivery, "REVIEWED_SPEECH", route)
    return route


def _encode(path, seconds):
    subprocess.run(
        [
            str(get_ffmpeg_exe()),
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=8000",
            "-t",
            str(seconds),
            "-threads",
            "1",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "16k",
            str(path),
        ],
        check=True,
        timeout=30,
    )


@pytest.mark.parametrize("seconds", [299, 300, 420, 421])
def test_decoded_mp3_duration_boundaries(tmp_path, seconds):
    path = tmp_path / "actual.mp3"
    _encode(path, seconds)
    if 300 <= seconds <= 420:
        assert verified_audio(path) == pytest.approx(seconds, abs=0.01)
    else:
        with pytest.raises(ValueError, match="seconds"):
            verified_audio(path)


def test_mp3_byte_limit_is_checked(tmp_path):
    path = tmp_path / "oversized.mp3"
    with path.open("wb") as handle:
        handle.truncate(5_000_001)
    with pytest.raises(ValueError, match="size"):
        verified_audio(path)


@pytest.fixture(scope="module")
def encoded(tmp_path_factory):
    path = tmp_path_factory.mktemp("audio-fixture") / "fixture.mp3"
    _encode(path, 320)
    return path.read_bytes()


def _setup(db):
    public = {
        "cards": [
            {
                "name": "Feedback delay",
                "structure": "Unverified inputs propagate errors.",
                "condition": "Subsequent work uses the input",
                "limit": "An independent check catches errors",
                "evidence": {
                    "text": "<script>original fixture</script>",
                    "start": 3.2,
                    "end": 8.0,
                    "verified": "verified",
                    "url": "https://www.youtube.com/watch?v=abcdefghijk&t=3s",
                },
            }
        ]
    }
    with db.connection:
        db.connection.execute(
            "INSERT INTO daily_digests VALUES (?, '2026-01-01', 'UTC', ?, ?, ?)",
            (ISSUE, json.dumps(public), "English synthetic narration.", '{"private":"marker"}'),
        )
    OperationLedger(db).configure(
        datetime.now(UTC).strftime("%Y-%m"), 100_000, protected_nanos=1000
    )


def _mock(encoded):
    return Mock(
        synthesize=Mock(return_value=AudioReply("speech-fixture", encoded, 5)),
        create_page=Mock(return_value=URL),
        send_audio=Mock(return_value=17),
    )


def _step(worker):
    return worker.step(ISSUE, CHAT, VOICE, TARIFF)


@pytest.mark.parametrize("phase", ["synthesize", "create_page", "send_audio"])
def test_unknown_response_blocks_retry_until_manual_confirmation(tmp_path, encoded, phase):
    transport = _mock(encoded)
    blocked = getattr(transport, phase)
    blocked.side_effect = TimeoutError("synthetic response lost")
    path = tmp_path / "queue.sqlite3"
    with SQLiteStore(path) as db:
        _setup(db)
        worker = DeliveryWorker(db, transport, tmp_path / "artifacts")
        if phase != "synthesize":
            assert _step(worker) == "audio"
        if phase == "send_audio":
            assert _step(worker) == "page"
        with pytest.raises(OperationBlockedError):
            _step(worker)
    with SQLiteStore(path) as db:
        worker = DeliveryWorker(db, transport, tmp_path / "artifacts")
        with pytest.raises(OperationBlockedError):
            _step(worker)
        if phase == "synthesize":
            worker.confirm_audio(ISSUE, AudioReply("speech-fixture", encoded, 5))
            assert _step(worker) == "audio"
        if phase != "send_audio":
            if phase == "create_page":
                worker.confirm_page(ISSUE, URL)
            assert _step(worker) == "page"
        if phase == "send_audio":
            worker.confirm_audio_message(ISSUE, CHAT, VOICE, TARIFF.model, 17)
        assert _step(worker) == "delivered"
        assert _step(worker) == "delivered"
        row = db.connection.execute(
            "SELECT audio_seconds,page_url,message_id FROM delivery_jobs"
        ).fetchone()
        assert tuple(row) == (320.0, URL, 17)
    assert (
        transport.synthesize.call_count
        == transport.create_page.call_count
        == transport.send_audio.call_count
        == 1
    )
    nodes = json.dumps(transport.create_page.call_args.args[1])
    assert '"tag": "script"' not in nodes and "<script>original fixture</script>" in nodes
    assert "private" not in nodes


@pytest.mark.parametrize("step_index", [0, 1, 2])
def test_committed_receipt_survives_crash_before_local_phase_write(
    tmp_path, encoded, monkeypatch, step_index
):
    transport = _mock(encoded)
    path = tmp_path / "queue.sqlite3"
    expected = ["audio", "page", "delivered"]
    with SQLiteStore(path) as db:
        _setup(db)
        worker = DeliveryWorker(db, transport, tmp_path / "artifacts")
        for status in expected[:step_index]:
            assert _step(worker) == status
        execute = worker.ledger.execute

        def interrupted(*args, **kwargs):
            execute(*args, **kwargs)
            raise RuntimeError("crash after commit")

        monkeypatch.setattr(worker.ledger, "execute", interrupted)
        with pytest.raises(RuntimeError, match="crash after commit"):
            _step(worker)
    with SQLiteStore(path) as db:
        worker = DeliveryWorker(db, transport, tmp_path / "artifacts")
        for status in expected[step_index:]:
            assert _step(worker) == status
        assert _step(worker) == "delivered"
    assert (
        transport.synthesize.call_count
        == transport.create_page.call_count
        == transport.send_audio.call_count
        == 1
    )


def test_raw_speech_response_without_vendor_id_keeps_reserve_and_reuses_audio(
    tmp_path, encoded, reviewed, monkeypatch
):
    monkeypatch.setattr(delivery, "REVIEWED_SPEECH", replace(reviewed, speed=0.85))
    seen = []

    def audio_response(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, content=encoded, headers={"Content-Type": "audio/mpeg"})

    with (
        httpx.Client(transport=httpx.MockTransport(audio_response)) as client,
        SQLiteStore(tmp_path / "queue.sqlite3") as db,
    ):
        _setup(db)
        wire = HttpDeliveryTransport(
            client,
            speech_key="fixture",
            telegraph_token="fixture",
            telegram_token="1:fixture",
            speech_speed=0.85,
        )
        worker = DeliveryWorker(db, wire, tmp_path / "artifacts", speech_speed=0.85)
        assert _step(worker) == "audio"
        assert seen[0]["speed"] == 0.85
        row = db.connection.execute(
            "SELECT reserve_nanos,actual_nanos,receipt_id FROM operations"
        ).fetchone()
        assert row[0] > 0 and row[1] is None
        assert row[2].startswith("tts-artifact:")
        with db.connection:
            db.connection.execute("UPDATE delivery_jobs SET audio_sha=NULL,audio_seconds=NULL")
        assert _step(worker) == "audio"
        assert len(seen) == 1
        assert seen[0]["provider"] == {"only": ["deepinfra"], "allow_fallbacks": False}
        with pytest.raises(OperationBlockedError, match="charge"):
            _step(worker)
        row = db.connection.execute("SELECT * FROM operations").fetchone()
        assert json.loads(row["tariff_json"])["unit"] == "unicode_codepoint"
        assert row["input_units"] == row["reserve_nanos"] == 28
        assert row["output_units"] == 0
        key = row["operation_key"]
        with pytest.raises(OperationBlockedError):
            worker.ledger.reconcile_speech(key, "wrong", "gen-a", 5)
        for _ in range(2):
            worker.ledger.reconcile_speech(key, row["request_hash"], "gen-a", 5)
        assert worker.ledger.charge_confirmed(key)
        with pytest.raises(OperationBlockedError):
            worker.ledger.reconcile_speech(key, row["request_hash"], "gen-a", 6)
        assert len(seen) == 1


def test_unbounded_output_would_exceed_the_old_reserve(tmp_path):
    from knowledge_factory.core.operations import BudgetBlockedError

    paid = Tariff("v2", "fixture-tts", 1, 10, 1)
    length = len("English synthetic narration.")
    assert paid.quote(length, 0) == 28 < paid.quote(length, 100) == 1028
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        _setup(db)
        wire = Mock()
        with pytest.raises(BudgetBlockedError):
            DeliveryWorker(db, wire, tmp_path).step(ISSUE, CHAT, VOICE, paid)
        assert not wire.mock_calls
        assert db.connection.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 0


@pytest.mark.parametrize(
    "change",
    [
        None,
        {"input_nanos": 2},
        {"unit": "tokens"},
        {"provider": "fallback"},
        {"voice": "other"},
        {"max_input": 27},
        {"expires_at": 0},
        {"output_nanos": 1},
    ],
)
def test_unreviewed_or_incompatible_route_stops_before_post(
    tmp_path, reviewed, monkeypatch, change
):
    from knowledge_factory.core.operations import BudgetBlockedError

    contract = None if change is None else replace(reviewed, **change)
    monkeypatch.setattr(delivery, "REVIEWED_SPEECH", contract)
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        _setup(db)
        wire = Mock()
        with pytest.raises(BudgetBlockedError):
            _step(DeliveryWorker(db, wire, tmp_path))
        assert not wire.mock_calls


@pytest.mark.parametrize("bad", [b"not an mp3", b""])
def test_invalid_paid_audio_never_reaches_page_or_chat(tmp_path, bad):
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        _setup(db)
        wire = _mock(bad)
        worker = DeliveryWorker(db, wire, tmp_path)
        assert _step(worker) == _step(worker) == "invalid_audio"
        assert wire.synthesize.call_count == 1
        assert db.connection.execute("SELECT actual_nanos FROM operations").fetchone()[0] == 5
        wire.create_page.assert_not_called()
        wire.send_audio.assert_not_called()


def test_exact_byte_limit_is_decoded(tmp_path, encoded):
    # Replace the ID3 tag with correctly sized padding, preserving the audio frames.
    assert encoded.startswith(b"ID3")
    size = sum(b << shift for b, shift in zip(encoded[6:10], (21, 14, 7, 0), strict=True))
    frames = encoded[10 + size :]
    padding = 5_000_000 - 10 - len(frames)
    header = b"ID3\x04\x00\x00" + bytes((padding >> shift) & 127 for shift in (21, 14, 7, 0))
    path = tmp_path / "limit.mp3"
    path.write_bytes(header + bytes(padding) + frames)
    assert path.stat().st_size == 5_000_000
    assert verified_audio(path) == pytest.approx(320, abs=0.01)


def test_backup_media_must_be_present_private_and_match_its_receipt(tmp_path, encoded):
    from knowledge_factory.ops.backup import create_backup, restore_backup

    path = tmp_path / "queue.sqlite3"
    with SQLiteStore(path) as db:
        _setup(db)
        worker = DeliveryWorker(db, _mock(encoded), tmp_path / "audio")
        assert _step(worker) == "audio"
    backup = create_backup(path, tmp_path / "backup")
    restored = restore_backup(backup.directory, tmp_path / "restored")
    audio = restored.directory / "audio" / f"{ISSUE}.mp3"
    assert audio.read_bytes() == encoded and audio.stat().st_mode & 0o777 == 0o600
    archived = backup.directory / "audio" / audio.name
    archived.write_bytes(b"damaged")
    with pytest.raises(ValueError, match="audio"):
        restore_backup(backup.directory, tmp_path / "bad-hash")
    archived.unlink()
    with pytest.raises(ValueError, match="audio"):
        restore_backup(backup.directory, tmp_path / "lost")


def test_reconciled_delivery_is_not_sent_again_on_the_next_run(tmp_path, encoded):
    import time

    from knowledge_factory.core.operations import request_fingerprint
    from knowledge_factory.ops.backup import create_backup, restore_backup
    from knowledge_factory.ops.recovery import reconcile
    from knowledge_factory.pipeline.digest import SCRIPT_VERSION

    path = tmp_path / "queue.sqlite3"
    wire = _mock(encoded)
    with SQLiteStore(path) as db:
        _setup(db)
        row = db.connection.execute("SELECT public_json,script FROM daily_digests").fetchone()
        script_hash = request_fingerprint(row["script"])
        public = json.loads(row["public_json"])
        public.update(script_version=SCRIPT_VERSION, script_hash=script_hash)
        with db.connection:
            db.connection.execute("UPDATE daily_digests SET public_json=?", (json.dumps(public),))
        before = create_backup(path, tmp_path / "before")
        worker = DeliveryWorker(db, wire, tmp_path / "audio")
        assert [_step(worker) for _ in range(3)] == ["audio", "page", "delivered"]
        after = create_backup(path, tmp_path / "after")
        # Simulate the independent records retained outside the lost volume.
        hashes = dict(db.connection.execute("SELECT operation_key,request_hash FROM operations"))
        digest = db.connection.execute("SELECT audio_sha FROM delivery_jobs").fetchone()[0]
    stale = restore_backup(before.directory, tmp_path / "stale").directory
    current = restore_backup(after.directory, tmp_path / "candidate").directory
    history = {
        "complete": True,
        "through": time.time(),
        "operations": [
            [key, hashes[key], receipt, cost]
            for key, receipt, cost in (
                (f"{ISSUE}:page", f"telegraph:{URL}", 0),
                (f"{ISSUE}:telegram", f"telegram:{CHAT}:17", 0),
                (f"{ISSUE}:tts", "tts:speech-fixture", 5),
            )
        ],
        "issues": [[ISSUE, SCRIPT_VERSION, script_hash, digest, URL, 17]],
    }
    with pytest.raises(ValueError, match="history"):
        reconcile(stale, history)
    approval = reconcile(current, history)
    reconcile(current, history, approve=approval)
    with SQLiteStore(current / "queue.sqlite3") as db:
        worker = DeliveryWorker(db, wire, current / "audio")
        assert _step(worker) == "delivered"
        next_id = "2" * 64
        with db.connection:
            db.connection.execute(
                "INSERT INTO daily_digests SELECT ?, '2026-01-02', timezone, public_json, "
                "script, NULL FROM daily_digests WHERE issue_id=?",
                (next_id, ISSUE),
            )
        wire.synthesize.return_value = AudioReply("speech-next", encoded, 5)
        wire.create_page.return_value = URL + "-next"
        wire.send_audio.return_value = 18
        assert [worker.step(next_id, CHAT, VOICE, TARIFF) for _ in range(4)] == [
            "audio",
            "page",
            "delivered",
            "delivered",
        ]
    assert (
        wire.synthesize.call_count == wire.create_page.call_count == wire.send_audio.call_count == 2
    )
