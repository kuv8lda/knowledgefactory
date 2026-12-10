"""Cue-aware fetch-step integration; external work is replaced by local fixtures."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from knowledge_factory import __main__ as cli
from knowledge_factory.core import storage
from knowledge_factory.core.config import AppSettings
from knowledge_factory.core.sqlite_store import LostLeaseError, SQLiteStore
from knowledge_factory.ingest import youtube


def transcript():
    return youtube.CuedTranscript(
        raw="WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nfresh words\n",
        format="vtt",
        cues=(youtube.TranscriptCue(0, 1.0, 3.0, "fresh words"),),
    )


def configure(monkeypatch):
    candidate = youtube.VideoCandidate(
        "https://www.youtube.com/watch?v=abcdefghijk", "abcdefghijk", "channel", "alpha"
    )
    monkeypatch.setattr(youtube, "iter_all_videos", lambda settings: iter([candidate]))
    monkeypatch.setattr(
        youtube,
        "get_video_metadata",
        lambda *args: youtube.VideoMetadata(candidate.url, candidate.video_id, "fresh title"),
    )
    return candidate


@pytest.mark.parametrize("has_subtitles", [True, False])
def test_fresh_fetch_never_reuses_untimed_legacy_file(tmp_path, monkeypatch, has_subtitles):
    configure(monkeypatch)
    legacy = Mock(return_value={"transcript": "old untimed transcript " * 20})
    monkeypatch.setattr(storage, "load_transcript", legacy)
    monkeypatch.setattr(storage, "load_processed", lambda: {"legacy-annotation"})
    fresh = transcript() if has_subtitles else youtube.CuedTranscript("", "vtt", ())
    fetch = Mock(return_value=fresh)
    monkeypatch.setattr(youtube, "fetch_cued_transcript", fetch)
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        results = list(cli._iter_videos_for_run(AppSettings(), queue=db))
        item = db.get("abcdefghijk")
        assert item["status"] == "fetched"
        assert item["payload"]["transcript_status"] == ("ready" if has_subtitles else "no_subs")
        assert item["lease_owner"] is None
        saved = db.load_cues("abcdefghijk")
        assert [cue["text"] for cue in saved] == (["fresh words"] if has_subtitles else [])
        assert len(results) == 1
        assert list(cli._iter_videos_for_run(AppSettings(), queue=db)) == []
    fetch.assert_called_once()
    legacy.assert_not_called()


def test_fetch_exception_is_retried_not_checkpointed(tmp_path, monkeypatch):
    configure(monkeypatch)
    fetch = Mock(side_effect=RuntimeError("temporary fetch failure"))
    monkeypatch.setattr(youtube, "fetch_cued_transcript", fetch)
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        assert list(cli._iter_videos_for_run(AppSettings(), queue=db)) == []
        item = db.get("abcdefghijk")
        assert item["status"] == "pending"
        assert item["retries"] == 1
        assert item["lease_owner"] is None
        assert item["next_attempt_at"] > 0
        assert db.load_cues("abcdefghijk") == []


def test_cue_checkpoint_is_atomic_and_fenced(tmp_path):
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        db.enqueue("abcdefghijk")
        claim = db.claim("worker", now=100, lease_seconds=10)
        cues = [{"cue_index": 0, "start_sec": 1, "end_sec": 3, "text": "fresh words"}]
        with pytest.raises(LostLeaseError):
            db.checkpoint_fetch(claim, {"transcript_sha256": "hash"}, cues, now=110)
        assert db.load_cues("abcdefghijk") == []
        with pytest.raises(Exception, match="CHECK constraint"):
            db.checkpoint_fetch(
                claim,
                {"transcript_sha256": "hash"},
                [*cues, {"cue_index": 1, "start_sec": 5, "end_sec": 2, "text": "invalid"}],
                now=101,
            )
        assert db.load_cues("abcdefghijk") == []
        assert db.get("abcdefghijk")["status"] == "pending"
        db.checkpoint_fetch(claim, {"transcript_sha256": "hash"}, cues, now=102)
        assert len(db.load_cues("abcdefghijk")) == 1
        assert db.get("abcdefghijk")["lease_owner"] is None


@pytest.mark.parametrize(
    "suffix,raw",
    [
        ("vtt", "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n<b>fresh &amp; clear</b>\n"),
        ("srt", "1\n00:00:01,000 --> 00:00:03,000\nfresh &amp; clear\n"),
    ],
)
def test_fetch_preserves_raw_and_original_cue_times(tmp_path, monkeypatch, suffix, raw):
    def download(args, settings, timeout):
        output = Path(args[args.index("-o") + 1].replace("%(ext)s", f"en.{suffix}"))
        output.write_text(raw)
        return 0, "", ""

    monkeypatch.setattr(youtube, "run_yt_dlp_retries", download)
    got = youtube.fetch_cued_transcript(
        "https://www.youtube.com/watch?v=abcdefghijk", AppSettings()
    )
    assert got.raw == raw
    assert got.cues == (youtube.TranscriptCue(0, 1.0, 3.0, "fresh & clear"),)


@pytest.mark.parametrize(
    "second_start,expected", [(2, ["repeat", "again"]), (4, ["repeat", "repeat again"])]
)
def test_rolling_dedup_does_not_remove_later_spoken_repetition(second_start, expected):
    raw = (
        "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nrepeat\n\n"
        f"00:00:0{second_start}.000 --> 00:00:05.000\nrepeat again\n"
    )
    assert [cue.text for cue in youtube._parse_subtitle_cues(raw)] == expected


def test_failed_download_is_not_no_subtitles(monkeypatch):
    monkeypatch.setattr(youtube, "run_yt_dlp_retries", lambda *a, **k: (1, "", "failure"))
    with pytest.raises(RuntimeError, match="subtitle"):
        youtube.fetch_cued_transcript("https://www.youtube.com/watch?v=abcdefghijk", AppSettings())


def test_fetch_only_cli_does_not_invoke_legacy_pipeline(tmp_path, monkeypatch):
    import argparse

    monkeypatch.setattr(cli._paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_setup_logger_if_needed", lambda *args: None)
    monkeypatch.setattr("knowledge_factory.core.config.get_settings", lambda: AppSettings())
    configure(monkeypatch)
    monkeypatch.setattr(youtube, "fetch_cued_transcript", lambda *a, **k: transcript())
    legacy = Mock(side_effect=AssertionError("legacy pipeline must not run"))
    monkeypatch.setattr(cli, "_run_pipeline_full", legacy)
    args = cli._build_parser().parse_args(["run", "--fetch-only", "--limit", "1"])
    assert isinstance(args, argparse.Namespace)
    assert args.func(args) == 0
    legacy.assert_not_called()
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        assert db.get("abcdefghijk")["status"] == "fetched"
