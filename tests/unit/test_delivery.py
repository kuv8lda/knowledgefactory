"""Decode actual local MP3 bytes and exercise external delivery with synthetic receipts."""

import json
import subprocess
from datetime import UTC, datetime
from unittest.mock import Mock

import httpx
import pytest
from imageio_ffmpeg import get_ffmpeg_exe

from knowledge_factory.core.operations import OperationBlockedError, OperationLedger, Tariff
from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.pipeline.delivery import (
    AudioReply,
    DeliveryWorker,
    HttpDeliveryTransport,
    verified_audio,
)

ISSUE = "1" * 64
CHAT = "-1001234567890"
VOICE = "fixture-voice"
URL = "https://telegra.ph/Synthetic-Issue-01"
TARIFF = Tariff("fixture-v1", "fixture-tts", 1, 0, 1)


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


def test_raw_speech_response_without_vendor_id_keeps_reserve_and_reuses_audio(tmp_path, encoded):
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
