"""Cue-aware fetch-step integration; external work is replaced by local fixtures."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from knowledge_factory import __main__ as cli
from knowledge_factory.core import storage
from knowledge_factory.core.config import AppSettings, SourcesYaml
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
    monkeypatch.setattr(youtube, "iter_manual_videos", lambda settings: iter([candidate]))
    monkeypatch.setattr(AppSettings, "load_sources_yaml", lambda self: SourcesYaml())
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
        assert item["skip_reason"] == (None if has_subtitles else "no_subs")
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


@pytest.mark.parametrize("suffix", ["vtt", "srt"])
def test_nonzero_download_returns_valid_cues(suffix):
    raw = transcript().raw if suffix == "vtt" else "1\n00:00:01,000 --> 00:00:03,000\nfresh words\n"

    def download(args, settings, timeout):
        output = Path(args[args.index("-o") + 1].replace("%(ext)s", f"ru.{suffix}"))
        output.write_text(raw)
        return (
            1,
            "",
            "ERROR: Unable to download video subtitles for 'en': HTTP Error 429: Too Many Requests",
        )

    got = youtube.fetch_cued_transcript("abcdefghijk", AppSettings(), download=download)
    assert got.raw == raw
    assert got.format == suffix
    assert got.cues == transcript().cues


def test_nonzero_download_uses_valid_cues_after_malformed_sibling():
    def download(args, settings, timeout):
        output = args[args.index("-o") + 1]
        Path(output.replace("%(ext)s", "aa.vtt")).write_text(
            "WEBVTT\n\n00:00:03.000 --> 00:00:01.000\nbad\n"
        )
        Path(output.replace("%(ext)s", "ru.vtt")).write_text(transcript().raw)
        return 1, "", "HTTP Error 429: Too Many Requests"

    got = youtube.fetch_cued_transcript("abcdefghijk", AppSettings(), download=download)
    assert got.raw == transcript().raw
    assert got.cues == transcript().cues


def test_nonzero_download_without_cues_remains_error():
    def download(args, settings, timeout):
        Path(args[args.index("-o") + 1].replace("%(ext)s", "ru.vtt")).write_text("WEBVTT\n")
        return 1, "", "HTTP Error 429: Too Many Requests"

    with pytest.raises(RuntimeError, match="subtitle download"):
        youtube.fetch_cued_transcript("abcdefghijk", AppSettings(), download=download)


def test_zero_download_with_only_malformed_subtitle_remains_parse_error():
    def download(args, settings, timeout):
        Path(args[args.index("-o") + 1].replace("%(ext)s", "ru.vtt")).write_text(
            "WEBVTT\n\n00:00:03.000 --> 00:00:01.000\nbad\n"
        )
        return 0, "", ""

    with pytest.raises(ValueError, match="subtitle"):
        youtube.fetch_cued_transcript("abcdefghijk", AppSettings(), download=download)


def test_queue_scans_all_ids_without_playlist_order_assumption(tmp_path, monkeypatch):
    import json
    import subprocess

    from knowledge_factory.ingest import manifest

    channel = "https://www.youtube.com/@alpha"
    monkeypatch.setattr(
        AppSettings, "load_sources_yaml", lambda self: SourcesYaml(youtube_channels=[channel])
    )
    monkeypatch.setattr(youtube, "iter_manual_videos", lambda settings: iter([]))
    legacy = Mock(side_effect=AssertionError("legacy capped scan must not run"))
    monkeypatch.setattr(youtube, "iter_all_videos", legacy)
    monkeypatch.setattr(youtube, "fetch_channel_videos", legacy)
    outputs = [(["abcdefghijk"], 0), (["abcdefghijk", "lmnopqrstuv"], 0), (["wxyzABCDEFG"], 1)]

    def run(command, **options):
        ids, code = outputs.pop(0)
        for video_id in ids:
            options["stdout"].write(json.dumps({"id": video_id}) + "\n")
        return subprocess.CompletedProcess(command, code)

    monkeypatch.setattr(manifest.subprocess, "run", run)
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        monkeypatch.setattr(db, "claim", lambda *a, **k: None)
        settings = AppSettings()
        assert list(cli._iter_videos_for_run(settings, queue=db)) == []
        fp = manifest.channel_fingerprint(channel)
        assert db.get_channel_watermark(channel, fp)["cursor"] == "abcdefghijk"
        assert list(cli._iter_videos_for_run(settings, queue=db)) == []
        assert db.count() == 2  # Old ID first must not hide the new ID after it.
        before = db.get_channel_watermark(channel, fp)
        assert list(cli._iter_videos_for_run(settings, queue=db)) == []
        assert db.count() == 3  # Valid partial rows are still queued.
        after = db.get_channel_watermark(channel, fp)
        assert after["cursor"] == before["cursor"]
        assert after["last_complete_at"] == before["last_complete_at"]
    legacy.assert_not_called()


def test_queue_window_and_fingerprint_change_never_claim_complete(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from knowledge_factory.ingest import manifest

    channel = "https://www.youtube.com/@alpha"
    monkeypatch.setattr(
        AppSettings, "load_sources_yaml", lambda self: SourcesYaml(youtube_channels=[channel])
    )
    monkeypatch.setattr(youtube, "iter_manual_videos", lambda settings: iter([]))
    calls = []

    @contextmanager
    def scan(source, output, *, window_size=None):
        calls.append((source, window_size))
        yield manifest.ScanResult(iter(["lmnopqrstuv"]), False, window_size, None)

    monkeypatch.setattr(manifest, "scan_channel_inventory", scan)
    monkeypatch.setattr(manifest, "channel_fingerprint", lambda source: "new-fingerprint")
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        db.checkpoint_channel_scan(
            channel,
            "old-fingerprint",
            ["abcdefghijk"],
            complete=True,
            cursor="abcdefghijk",
            now=100,
        )
        monkeypatch.setattr(db, "claim", lambda *a, **k: None)
        assert list(cli._iter_videos_for_run(AppSettings(), queue=db, scan_window=5)) == []
        assert calls == [(channel, 5)]
        assert db.count() == 2
        assert db.get_channel_watermark(channel, "old-fingerprint")["last_complete_at"] == 100
        assert db.get_channel_watermark(channel, "new-fingerprint") is None


@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.parametrize("empty", [True, False])
def test_queue_completion_gate_and_interleaved_ids(tmp_path, monkeypatch, complete, empty):
    from contextlib import contextmanager

    from knowledge_factory.ingest import manifest

    channel = "https://www.youtube.com/@alpha"
    ids = [] if empty else ["abcdefghijk", "lmnopqrstuv", "wxyzABCDEFG", "HIJKLMNOPQR"]
    monkeypatch.setattr(
        AppSettings, "load_sources_yaml", lambda self: SourcesYaml(youtube_channels=[channel])
    )
    monkeypatch.setattr(youtube, "iter_manual_videos", lambda settings: iter([]))

    @contextmanager
    def scan(*args, **kwargs):
        yield manifest.ScanResult(iter(ids), complete, None if complete else 4, None)

    monkeypatch.setattr(manifest, "scan_channel_inventory", scan)
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        fingerprint = manifest.channel_fingerprint(channel)
        db.checkpoint_channel_scan(
            channel,
            fingerprint,
            ["abcdefghijk", "wxyzABCDEFG"],
            complete=True,
            cursor="wxyzABCDEFG",
            now=100,
        )
        before = db.get_channel_watermark(channel, fingerprint)
        checkpoint = Mock(wraps=db.checkpoint_channel_scan)
        monkeypatch.setattr(db, "checkpoint_channel_scan", checkpoint)
        monkeypatch.setattr(db, "claim", lambda *a, **k: None)
        assert list(cli._iter_videos_for_run(AppSettings(), queue=db)) == []
        after = db.get_channel_watermark(channel, fingerprint)
        assert db.count() == (2 if empty else 4)
        for video_id in ids:
            assert db.get(video_id) is not None
        if complete:
            checkpoint.assert_called_once()
            assert after["last_complete_at"] > 100
            assert after["cursor"] == (None if empty else ids[0])
        else:
            checkpoint.assert_not_called()
            assert after == before


def test_fetch_only_cli_accepts_explicit_scan_window(tmp_path, monkeypatch):
    monkeypatch.setattr(cli._paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_setup_logger_if_needed", lambda *args: None)
    monkeypatch.setattr("knowledge_factory.core.config.get_settings", lambda: AppSettings())
    run = Mock(return_value=iter([]))
    monkeypatch.setattr(cli, "_iter_videos_for_run", run)
    args = cli._build_parser().parse_args(
        ["run", "--fetch-only", "--scan-window", "5", "--limit", "1"]
    )
    assert args.func(args) == 0
    assert run.call_args.kwargs["scan_window"] == 5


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


def test_fetch_only_regular_window_and_explicit_inventory(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from knowledge_factory.core import config
    from knowledge_factory.ingest import manifest

    candidate = configure(monkeypatch)
    channels = ["https://www.youtube.com/@alpha", "https://www.youtube.com/@beta"]
    videos = ("lmnopqrstuv", "wxyzABCDEFG")
    monkeypatch.setattr(
        AppSettings, "load_sources_yaml", lambda self: SourcesYaml(youtube_channels=channels)
    )
    settings = AppSettings(processing={"scan_window": 7})
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "_setup_logger_if_needed", lambda _settings: None)
    monkeypatch.setattr(cli._paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli._paths, "ensure_all_dirs", lambda: None)
    fetch = Mock(return_value=transcript())
    monkeypatch.setattr(youtube, "fetch_cued_transcript", fetch)
    calls = []

    @contextmanager
    def scan(channel, output, *, window_size):
        calls.append(window_size)
        yield manifest.ScanResult(
            iter([videos[channels.index(channel)]]), window_size is None, window_size, None
        )

    monkeypatch.setattr(manifest, "scan_channel_inventory", scan)
    assert cli.main(["run", "--fetch-only"]) == 0
    assert calls == [7, 7]
    assert fetch.call_count == 3
    assert cli.main(["run", "--fetch-only", "--full-inventory"]) == 0
    assert calls == [7, 7, None, None]
    assert fetch.call_count == 3
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        assert db.count() == 3
        assert db.get(candidate.video_id)["status"] == "fetched"
        for channel in channels:
            assert db.get_channel_watermark(channel, manifest.channel_fingerprint(channel))
